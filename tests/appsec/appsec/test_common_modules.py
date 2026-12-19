import builtins
import contextlib
import copy
import pathlib
import types
from unittest import mock

import pytest
from wrapt import FunctionWrapper

from ddtrace.appsec._asm_request_context import _RASP_SUBCONTEXT
import ddtrace.appsec._common_module_patches as cmp
from ddtrace.appsec._common_module_patches import _RaspContext
from ddtrace.appsec._common_module_patches import _ScopedRaspContext
from ddtrace.appsec._common_module_patches import _SsrfHttpConnectionGetresponse
from ddtrace.appsec._common_module_patches import _SsrfHttpConnectionRequest
from ddtrace.appsec._common_module_patches import _SsrfOpenerDirectorOpen
from ddtrace.appsec._common_module_patches import _SsrfUrllib3MakeRequest
from ddtrace.appsec._common_module_patches import _SsrfUrllib3Urlopen
from ddtrace.appsec._common_module_patches import patch_common_modules
from ddtrace.appsec._common_module_patches import unpatch_common_modules
from ddtrace.appsec._constants import EXPLOIT_PREVENTION
from ddtrace.appsec._constants import WAF_ACTIONS
from ddtrace.appsec._utils import DDWaf_result
from ddtrace.appsec._utils import _observator
from ddtrace.internal import core
from ddtrace.internal._exceptions import BlockingException
from ddtrace.internal.compat import is_at_least_py
from ddtrace.internal.module import ModuleWatchdog
from ddtrace.internal.security._patch_utils import try_unwrap
from ddtrace.internal.security._patch_utils import try_wrap_function_wrapper
from ddtrace.internal.settings.asm import config as asm_config
from ddtrace.internal.wrapping.context import WrappingContext
from ddtrace.internal.wrapping.hooks import _MODULE_HOOKS
from ddtrace.internal.wrapping.hooks import _WRAPPING_CONTEXTS
from ddtrace.internal.wrapping.hooks import try_unwrap_context
from ddtrace.internal.wrapping.hooks import try_wrap_context
from tests.appsec.utils import assert_nested_request_isolated
from tests.appsec.utils import local_http_server


def test_patch_read():
    unpatch_common_modules()
    copy_open = copy.deepcopy(open)

    assert copy_open is open
    assert type(open) is types.BuiltinFunctionType
    assert not isinstance(open, FunctionWrapper)
    assert not isinstance(copy_open, FunctionWrapper)
    assert isinstance(open, types.BuiltinFunctionType)


def test_patch_read_enabled():
    unpatch_common_modules()
    original_open = open
    try:
        patch_common_modules()
        copy_open = copy.deepcopy(open)

        assert type(open) is FunctionWrapper
        assert isinstance(copy_open, FunctionWrapper)
        assert isinstance(open, FunctionWrapper)
        assert hasattr(open, "__wrapped__")
        assert open.__wrapped__ is original_open
    finally:
        unpatch_common_modules()


def test_patch_common_modules_unregisters_module_hooks():
    unpatch_common_modules()
    watchdog = ModuleWatchdog._instance
    assert watchdog is not None
    initial_hooks = {module: tuple(hooks) for module, hooks in watchdog._hook_map.items() if hooks}

    try:
        patch_common_modules()
        patched_hooks = sum(len(hooks) for hooks in watchdog._hook_map.values())
        assert patched_hooks > sum(len(hooks) for hooks in initial_hooks.values())

        patch_common_modules()
        assert sum(len(hooks) for hooks in watchdog._hook_map.values()) == patched_hooks
    finally:
        unpatch_common_modules()

    remaining_hooks = {module: tuple(hooks) for module, hooks in watchdog._hook_map.items() if hooks}
    assert remaining_hooks == initial_hooks


def test_opener_director_open_is_wrapped_with_a_context():
    """The urllib.request hook is a wrapping context, not a wrapt wrapper."""
    unpatch_common_modules()
    import urllib.request

    try:
        patch_common_modules()
        assert _SsrfOpenerDirectorOpen.is_wrapped(urllib.request.OpenerDirector.open)
        # No wrapt wrapper is installed on the attribute.
        assert not isinstance(urllib.request.OpenerDirector.open, FunctionWrapper)

        # Re-patching must stay a no-op rather than registering the context twice.
        patch_common_modules()
        assert _SsrfOpenerDirectorOpen.is_wrapped(urllib.request.OpenerDirector.open)
    finally:
        unpatch_common_modules()

    assert not _SsrfOpenerDirectorOpen.is_wrapped(urllib.request.OpenerDirector.open)


def test_opener_director_open_traceback_has_no_ddtrace_frames():
    """A connection error passing through the SSRF hook must not be attributed to ddtrace.

    A wrapt wrapper leaves its own frame in the traceback of every ordinary application
    error, which makes crash intake blame Datadog for customer bugs.
    """
    unpatch_common_modules()
    import traceback
    import urllib.request

    try:
        patch_common_modules()
        with pytest.raises(Exception) as raised:
            # Nothing listens on port 1, so this fails inside urllib, below our hook.
            urllib.request.urlopen("http://127.0.0.1:1/", timeout=1)

        frames = traceback.extract_tb(raised.value.__traceback__)
        ddtrace_frames = [frame.filename for frame in frames if "ddtrace" in frame.filename]
        assert not ddtrace_frames, ddtrace_frames
        assert any(frame.filename == __file__ for frame in frames)
    finally:
        unpatch_common_modules()


def test_opener_director_open_reads_fullurl_by_name():
    """The context reads the target's argument by name, replacing the old args/kwargs juggling.

    This is the riskiest part of the wrapt -> WrappingContext move: get the name wrong and RASP
    silently stops inspecting outgoing requests.
    """
    unpatch_common_modules()
    import urllib.request

    seen = []

    class _Recorder(_SsrfOpenerDirectorOpen):
        def __enter__(self):
            seen.append(self._locals().get("fullurl"))
            return super().__enter__()

    try:
        patch_common_modules()
        context = _SsrfOpenerDirectorOpen.extract(urllib.request.OpenerDirector.open)
        context.unwrap()
        _Recorder(urllib.request.OpenerDirector.open).wrap()

        with pytest.raises(Exception):
            urllib.request.urlopen("http://127.0.0.1:1/probe", timeout=1)
    finally:
        unpatch_common_modules()
        with contextlib.suppress(ValueError):
            _Recorder.extract(urllib.request.OpenerDirector.open).unwrap()

    assert seen == ["http://127.0.0.1:1/probe"]


@pytest.mark.parametrize("path", ["return", "error"])
def test_rasp_context_releases_its_core_context(path):
    """The core context opened in __enter__ must be released on the return and the error path.

    A leak would pin the context, and its full_url item, for the rest of the request.
    """
    import urllib.request

    context = _SsrfOpenerDirectorOpen(urllib.request.OpenerDirector.open)
    # Drive the lifecycle directly: RASP is inactive in this suite, so __enter__ would return
    # before opening a core context and the release paths would never be reached.
    _ScopedRaspContext.__enter__(context)
    context.set("use_body", False)
    context._open_core_context("url_open_analysis", full_url="http://127.0.0.1:1/", use_body=False)
    assert core.find_item("full_url") == "http://127.0.0.1:1/"

    if path == "return":
        # A plain object is not an HTTPResponse, so no WAF call is attempted.
        context.__return__(object())
    else:
        context.__exit__(ValueError, ValueError("boom"), None)

    assert core.find_item("full_url") is None


def test_blocking_exception_is_not_exception_derived():
    """RASP blocking depends on this and nothing else would catch a change.

    A registered context's __enter__ runs inside `except Exception: continue`, so a block deriving
    from Exception would be swallowed and the request would proceed unblocked.
    """
    assert issubclass(BlockingException, BaseException)
    assert not issubclass(BlockingException, Exception)


def _blocking_waf_result():
    return DDWaf_result(1, [], {WAF_ACTIONS.BLOCK_ACTION: {}}, 0.0, 0.0, False, _observator(), {})


@contextlib.contextmanager
def _downstream_url(full_url):
    """Publish full_url in a thread-local core context, the way the outer client hooks do.

    The root context is the ContextVar default, so a URL published there is visible to ddtrace's
    own writer threads, whose flush requests would consume the RASP decision meant for the test.
    """
    with core.context_with_data("test.downstream_request"):
        core.set_item("full_url", full_url)
        yield


def test_http_connection_request_blocks_on_a_waf_block_decision():
    """A SSRF_REQ block must still propagate out of the migrated http.client hook."""
    unpatch_common_modules()
    import http.client

    from ddtrace.contrib.internal.httplib.patch import unpatch as httplib_unpatch

    httplib_unpatch()
    try:
        patch_common_modules()
        with (
            _downstream_url("http://127.0.0.1:1/"),
            mock.patch.object(cmp, "get_rasp_capability", return_value=True),
            mock.patch.object(cmp, "get_active_asm_context", return_value=mock.Mock(downstream_requests=0)),
            mock.patch.object(cmp, "call_waf_callback", return_value=_blocking_waf_result()) as call_waf,
            mock.patch.object(cmp, "get_blocked", return_value={"status_code": 403}),
        ):
            # __enter__ runs at function entry, so this blocks before any socket work.
            conn = http.client.HTTPConnection("127.0.0.1", 1, timeout=1)
            with pytest.raises(BlockingException) as raised:
                conn.request("GET", "/")

        assert raised.value.args[3] == "http://127.0.0.1:1/"
        # A context leaves no wrapper frame, so the crop anchor must name the wrapped function.
        assert call_waf.call_args.kwargs["crop_trace"] == "request"
    finally:
        unpatch_common_modules()


def test_a_blocked_request_leaves_no_wrapping_storage_behind():
    """A block leaves through BaseException before the wrapped body starts.

    The context is then absent from the universal context's entered list, so nothing pops the
    storage its __enter__ pushed and the ContextVar chains a dict per blocked request.
    """
    unpatch_common_modules()
    import http.client

    from ddtrace.contrib.internal.httplib.patch import unpatch as httplib_unpatch
    from ddtrace.internal.wrapping.context import _UniversalWrappingContext

    httplib_unpatch()
    try:
        patch_common_modules()
        concrete = _WRAPPING_CONTEXTS[("http.client", "HTTPConnection.request")]
        universal = _UniversalWrappingContext.extract(concrete.__wrapped__)

        for _ in range(3):
            with (
                _downstream_url("http://127.0.0.1:1/"),
                mock.patch.object(cmp, "get_rasp_capability", return_value=True),
                mock.patch.object(cmp, "get_active_asm_context", return_value=mock.Mock(downstream_requests=0)),
                mock.patch.object(cmp, "call_waf_callback", return_value=_blocking_waf_result()),
                mock.patch.object(cmp, "get_blocked", return_value={"status_code": 403}),
            ):
                conn = http.client.HTTPConnection("127.0.0.1", 1, timeout=1)
                with pytest.raises(BlockingException):
                    conn.request("GET", "/")

        # Unset on both, or every blocked request chains another storage dict onto the thread.
        assert concrete._storage.get() is None
        assert universal._storage.get() is None
    finally:
        httplib_unpatch()
        unpatch_common_modules()


@pytest.mark.skipif(not is_at_least_py(3, 11), reason="Pre-3.11 wrapping uses different failed-entry cleanup semantics")
def test_blocked_recursive_call_restores_the_outer_call_storage():
    """A block during a recursive call's entry must only unwind that call.

    The contexts it already entered exit, and the outer call keeps its own storage.
    """
    from ddtrace.internal.wrapping.context import _UniversalWrappingContext

    exited = []

    class _Entered(WrappingContext):
        __priority__ = -1

        def __enter__(self):
            super().__enter__()
            self.set("value", self.get_local("value"))
            return self

        def __exit__(self, *exc):
            exited.append(self.get("value"))
            super().__exit__(*exc)

    class _Blocker(WrappingContext):
        def __enter__(self):
            super().__enter__()
            if self.get_local("value") == "inner":
                raise BlockingException("blocked")
            return self

    def target(value):
        if value == "outer":
            outer_storage = [context._storage.get() for context in (entered, blocker, universal)]
            with pytest.raises(BlockingException):
                target("inner")
            for context, storage in zip((entered, blocker, universal), outer_storage):
                assert context._storage.get() is storage
            assert entered.get("value") == "outer"
        return value

    entered = _Entered(target)
    blocker = _Blocker(target)
    entered.wrap()
    blocker.wrap()
    universal = _UniversalWrappingContext.extract(target)
    try:
        assert target("outer") == "outer"
        assert exited == ["inner"]
        assert all(context._storage.get() is None for context in (entered, blocker, universal))
    finally:
        blocker.unwrap()
        entered.unwrap()


def test_a_concurrent_request_does_not_consume_the_pending_block():
    """A downstream URL is per-request state, so another thread's request must not consume it.

    ddtrace's writer threads flush through http.client.HTTPConnection.request, and they share the
    root core context with the test, so a URL published there would arm the hook for them too.
    """
    unpatch_common_modules()
    import http.client
    import threading

    from ddtrace.contrib.internal.httplib.patch import unpatch as httplib_unpatch

    httplib_unpatch()
    try:
        patch_common_modules()
        with (
            _downstream_url("http://127.0.0.1:1/"),
            mock.patch.object(cmp, "get_rasp_capability", return_value=True),
            mock.patch.object(cmp, "get_active_asm_context", return_value=mock.Mock(downstream_requests=0)),
            mock.patch.object(cmp, "call_waf_callback", return_value=_blocking_waf_result()),
            mock.patch.object(cmp, "get_blocked", return_value={"status_code": 403}),
        ):

            def flush():
                with contextlib.suppress(BaseException):
                    http.client.HTTPConnection("127.0.0.1", 1, timeout=1).request("GET", "/flush")

            thread = threading.Thread(target=flush)
            thread.start()
            thread.join()

            conn = http.client.HTTPConnection("127.0.0.1", 1, timeout=1)
            with pytest.raises(BlockingException):
                conn.request("GET", "/")
    finally:
        httplib_unpatch()
        unpatch_common_modules()


def test_http_client_request_traceback_has_no_ddtrace_frames():
    """The same guarantee as for urlopen, for the migrated http.client hooks.

    The httplib integration is unpatched here so this is about appsec's hook alone; that
    integration's wrapt wrapper would legitimately contribute a frame of its own.
    """
    unpatch_common_modules()
    import http.client
    import traceback

    from ddtrace.contrib.internal.httplib.patch import unpatch as httplib_unpatch

    httplib_unpatch()
    try:
        patch_common_modules()
        conn = http.client.HTTPConnection("127.0.0.1", 1, timeout=1)
        with pytest.raises(OSError) as raised:
            conn.request("GET", "/")

        frames = traceback.extract_tb(raised.value.__traceback__)
        ddtrace_frames = [frame.filename for frame in frames if "ddtrace" in frame.filename]
        assert not ddtrace_frames, ddtrace_frames
        assert any(frame.filename == __file__ for frame in frames)
    finally:
        unpatch_common_modules()


def test_a_failing_rasp_hook_does_not_break_the_request():
    """A bug inside the hook must not reach the customer: the request proceeds and fails on its own."""
    unpatch_common_modules()
    import urllib.request

    try:
        patch_common_modules()
        with mock.patch.object(cmp, "get_rasp_capability", side_effect=RuntimeError("boom")):
            with pytest.raises(Exception) as raised:
                urllib.request.urlopen("http://127.0.0.1:1/", timeout=1)

        assert not isinstance(raised.value, RuntimeError)
        assert isinstance(raised.value, OSError)
    finally:
        unpatch_common_modules()


def test_try_wrap_context_survives_a_wrap_failure():
    """Bytecode rewriting can fail on shapes the bytecode library cannot round-trip.

    Losing a RASP hook is acceptable; breaking the customer's patching is not.
    """
    key = ("http.client", "HTTPConnection.putrequest")

    class _Unwrappable(WrappingContext):
        def wrap(self):
            raise RuntimeError("bytecode cannot round-trip this")

    try:
        # http.client is already imported, so the module hook fires immediately.
        try_wrap_context(key[0], key[1], _Unwrappable)
        assert key not in _WRAPPING_CONTEXTS
    finally:
        try_unwrap_context(key[0], key[1])


def test_a_failing_enter_does_not_strand_the_core_context():
    """__enter__ must not raise, or the context is dropped from the universal entered list.

    Neither __return__ nor __exit__ would then run, so an opened core context would never be
    released and every later core.set_item on that thread would land in the orphan.
    """
    import urllib.request

    class _BrokenAfterOpen(_SsrfOpenerDirectorOpen):
        def _handle_enter(self):
            self._open_core_context("url_open_analysis", full_url="http://127.0.0.1:1/", use_body=False)
            raise RuntimeError("bug after the core context is open")

    context = _BrokenAfterOpen(urllib.request.OpenerDirector.open)
    _ScopedRaspContext.__enter__(context)
    context.__enter__()

    assert core.find_item("full_url") is None


def test_a_failing_return_does_not_reach_the_universal_context():
    """A raising __return__ sets the skip flag and strands this call's storage (APPSEC-69961).

    Swallowing here, as the debugger and selenium contexts do, also keeps a bug in the response
    analysis from surfacing to the customer.
    """
    import urllib.request

    class HTTPResponse:
        status = 200

        def getheaders(self):
            raise RuntimeError("bug in the response analysis")

    context = _SsrfOpenerDirectorOpen(urllib.request.OpenerDirector.open)
    _ScopedRaspContext.__enter__(context)
    context.set("use_body", False)
    context._open_core_context("url_open_analysis", full_url="http://127.0.0.1:1/", use_body=False)

    # Must not raise, and must still release the core context.
    context.__return__(HTTPResponse())
    assert core.find_item("full_url") is None


def test_try_wrap_context_rebinds_after_a_module_reload():
    """A reload gives the class new function objects, and those must get wrapped too.

    Keying only on (module, name) treated the key as proof the current target was wrapped, so the
    reloaded methods ran without RASP until a full unpatch/patch cycle.
    """
    import http.client

    key = ("http.client", "HTTPConnection.putrequest")
    original = http.client.HTTPConnection.__dict__["putrequest"]

    class _Ctx(WrappingContext):
        pass

    def reloaded(self, method, url, skip_host=False, skip_accept_encoding=False):
        return None

    try:
        try_wrap_context(key[0], key[1], _Ctx)
        first = _WRAPPING_CONTEXTS[key]
        assert first.__wrapped__ is original

        # Stand in for a reload: the attribute now holds a different function object.
        http.client.HTTPConnection.putrequest = reloaded
        for hook in _MODULE_HOOKS[key]:
            hook(http.client)

        rebound = _WRAPPING_CONTEXTS[key]
        assert rebound is not first
        assert rebound.__wrapped__ is reloaded
    finally:
        try_unwrap_context(key[0], key[1])
        http.client.HTTPConnection.putrequest = original


def _entered_context():
    """A _SsrfOpenerDirectorOpen with its core context open, without needing RASP enabled."""
    import urllib.request

    context = _SsrfOpenerDirectorOpen(urllib.request.OpenerDirector.open)
    _ScopedRaspContext.__enter__(context)
    context.set("use_body", False)
    context._open_core_context("url_open_analysis", full_url="http://127.0.0.1:1/", use_body=False)
    return context


def test_opener_director_open_reports_the_downstream_response():
    """The API10 down-response WAF call moved from inside a `with` block to __return__."""

    class HTTPResponse:  # production matches on the class name
        status = 200

        def getheaders(self):
            return [("Content-Type", "application/json")]

    context = _entered_context()
    with mock.patch.object(cmp, "call_waf_callback") as call_waf:
        context.__return__(HTTPResponse())

    call_waf.assert_called_once_with(
        {"DOWN_RES_STATUS": "200", "DOWN_RES_HEADERS": {"Content-Type": "application/json"}},
        rule_type=EXPLOIT_PREVENTION.TYPE.SSRF_RES,
    )


def test_opener_director_open_reports_a_downstream_http_error():
    """Same for the error path, which moved to __exit__."""

    class HTTPError(Exception):  # production matches on the class name
        code = 404
        headers = {"Content-Type": "text/html"}

    context = _entered_context()
    with mock.patch.object(cmp, "call_waf_callback") as call_waf:
        context.__exit__(HTTPError, HTTPError(), None)

    call_waf.assert_called_once_with(
        {"DOWN_RES_STATUS": "404", "DOWN_RES_HEADERS": {"Content-Type": "text/html"}},
        rule_type=EXPLOIT_PREVENTION.TYPE.SSRF_RES,
    )


def test_opener_director_open_skips_a_redirect_response():
    """3xx is handled deeper, in getresponse, so __return__ must not double-call the WAF."""

    class HTTPResponse:
        status = 302

        def getheaders(self):
            return []

    context = _entered_context()
    with mock.patch.object(cmp, "call_waf_callback") as call_waf:
        context.__return__(HTTPResponse())

    call_waf.assert_not_called()


@pytest.mark.parametrize("appsec_first", [True, False])
def test_http_client_context_coexists_with_httplib_contrib(appsec_first):
    """appsec bytecode-wraps the same HTTPConnection attributes that the httplib integration
    wrapt-wraps, so both mechanisms must survive either patch order.
    """
    unpatch_common_modules()
    import http.client

    from ddtrace.contrib.internal.httplib.patch import patch as httplib_patch
    from ddtrace.contrib.internal.httplib.patch import unpatch as httplib_unpatch

    httplib_unpatch()
    try:
        if appsec_first:
            patch_common_modules()
            httplib_patch()
        else:
            httplib_patch()
            patch_common_modules()

        request_ctx = _WRAPPING_CONTEXTS.get(("http.client", "HTTPConnection.request"))
        assert isinstance(request_ctx, _SsrfHttpConnectionRequest)
        assert isinstance(
            _WRAPPING_CONTEXTS.get(("http.client", "HTTPConnection.getresponse")),
            _SsrfHttpConnectionGetresponse,
        )

        # Being registered is not enough: the hook must actually run under both orders, or
        # RASP silently stops inspecting downstream requests.
        entered = []
        conn = http.client.HTTPConnection("127.0.0.1", 1, timeout=1)

        class _Probe(_SsrfHttpConnectionRequest):
            def __enter__(self):
                result = super().__enter__()
                frame_locals = self._locals()
                if frame_locals.get("self") is conn:
                    entered.append((frame_locals.get("method"), frame_locals.get("url")))
                return result

        request_fn = request_ctx.__wrapped__
        request_ctx.unwrap()
        probe = _Probe(request_fn)
        probe.wrap()

        # Both layers still deliver a working client: a refused connection must surface as
        # OSError, not as an instrumentation error.
        with pytest.raises(OSError):
            conn.request("GET", "/")

        assert entered == [("GET", "/")]
    finally:
        with contextlib.suppress(Exception):
            probe.unwrap()
        httplib_unpatch()
        unpatch_common_modules()


def _code_sizes():
    import http.client
    import urllib.request

    return {
        "request": len(http.client.HTTPConnection.__dict__["request"].__code__.co_code),
        "getresponse": len(http.client.HTTPConnection.__dict__["getresponse"].__code__.co_code),
        "open": len(urllib.request.OpenerDirector.__dict__["open"].__code__.co_code),
    }


def test_context_unpatch_restores_the_original_bytecode():
    """Unpatching must really release the function, whatever else is wrapped on the attribute.

    Unwrapping a contrib proxy instead no-ops, so each cycle rewrites on top of the last until the
    bytecode library cannot parse it - which surfaces as a KeyError in some unrelated test.
    """
    from ddtrace.contrib.internal.httplib.patch import patch as httplib_patch
    from ddtrace.contrib.internal.httplib.patch import unpatch as httplib_unpatch

    unpatch_common_modules()
    httplib_unpatch()
    baseline = _code_sizes()

    try:
        for cycle in range(6):
            # Alternate the order so both interleavings with the httplib integration are covered.
            if cycle % 2:
                httplib_patch()
                patch_common_modules()
            else:
                patch_common_modules()
                httplib_patch()
            httplib_unpatch()
            unpatch_common_modules()
            assert _code_sizes() == baseline, f"bytecode grew on cycle {cycle}"
    finally:
        httplib_unpatch()
        unpatch_common_modules()


@pytest.mark.parametrize(
    "builtin_function_name",
    [
        "all",
        "any",
        "ascii",
        "bin",
        "bool",
        "breakpoint",
        "bytearray",
        "bytes",
        "callable",
        "chr",
        "classmethod",
        "compile",
        "complex",
        "copyright",
        "credits",
        "delattr",
        "dict",
        "dir",
        "divmod",
        "enumerate",
        "eval",
        "exec",
        "exit",
        "filter",
        "float",
        "format",
        "frozenset",
        "getattr",
        "globals",
        "hasattr",
        "hash",
        "help",
        "hex",
        "id",
        "input",
        "int",
        "isinstance",
        "issubclass",
        "iter",
        "len",
        "license",
        "list",
        "locals",
        "map",
        "max",
        "memoryview",
        "min",
        "next",
        "object",
        "oct",
        "open",
        "ord",
        "pow",
        "print",
        "property",
        "quit",
        "range",
        "repr",
        "reversed",
        "round",
        "set",
        "setattr",
        "slice",
        "sorted",
        "staticmethod",
        "str",
        "sum",
        "super",
        "tuple",
        "vars",
        "zip",
    ],
)
def test_other_builtin_functions(builtin_function_name):
    def dummywrapper(callable, instance, args, kwargs):  # noqa: A002
        return callable(*args, **kwargs)

    try:
        try_wrap_function_wrapper("builtins", builtin_function_name, dummywrapper)

        original_func = getattr(builtins, builtin_function_name)
        copy_func = copy.deepcopy(original_func)

        assert type(original_func) is FunctionWrapper
        assert isinstance(copy_func, FunctionWrapper)
        assert isinstance(original_func, FunctionWrapper)
        assert hasattr(original_func, "__wrapped__")
    finally:
        try_unwrap("builtins", builtin_function_name)


def test_urllib3_poolmanager_redirect_inspects_absolute_target():
    """The URL handed to the downstream hook must be the absolute redirected target.

    PoolManager calls HTTPConnectionPool.urlopen with the relative URI, so a naive read stores a
    value with no host at all. Drives a real redirect rather than mocking the hop.
    """
    urllib3 = pytest.importorskip("urllib3")
    from http.server import BaseHTTPRequestHandler
    from http.server import ThreadingHTTPServer
    import threading

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/source":
                self.send_response(302)
                self.send_header("Location", "/target")
            else:
                self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args, **kwargs):
            pass  # silence test output

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    # Stand in for the real _make_request hook: record the inspected URL then release it, so the
    # set/discard flow across redirects is faithful. Drives the shipped urlopen context above it.
    inspected = []

    class _MakeRequestRecorder(_RaspContext):
        def __enter__(self):
            super().__enter__()
            inspected.append(core.find_item("full_url"))
            core.discard_item("full_url")
            return self

    core.discard_item("full_url")
    try_wrap_context("urllib3.connectionpool", "HTTPConnectionPool.urlopen", _SsrfUrllib3Urlopen)
    try_wrap_context("urllib3.connectionpool", "HTTPConnectionPool._make_request", _MakeRequestRecorder)
    try:
        # The context gates on the capability, where the old wrapt wrapper published the URL
        # unconditionally, so this has to be on for the URL to be published at all.
        with mock.patch.object(cmp, "get_rasp_capability", return_value=True):
            pool_manager = urllib3.PoolManager(num_pools=1)
            try:
                response = pool_manager.request("GET", f"http://127.0.0.1:{port}/source", timeout=10)
                assert response.status == 200
            finally:
                pool_manager.clear()
    finally:
        try_unwrap_context("urllib3.connectionpool", "HTTPConnectionPool.urlopen")
        try_unwrap_context("urllib3.connectionpool", "HTTPConnectionPool._make_request")
        core.discard_item("full_url")
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    assert inspected, "no downstream request was inspected"
    # The redirected hop must be inspected as an absolute URL carrying the target host.
    assert inspected[-1] == f"http://127.0.0.1:{port}/target", inspected


def test_the_getresponse_context_releases_storage_when_rasp_is_off():
    """The early return for the disabled path must still chain to super().

    Returning the value directly instead would chain one storage dict per call onto the context
    variable for the lifetime of the thread, which is what #20069 fixed in the selenium context.
    """
    import http.client

    context = _SsrfHttpConnectionGetresponse(http.client.HTTPConnection.getresponse)
    WrappingContext.__enter__(context)
    assert context._storage.get() is not None

    context.__return__(object())

    assert context._storage.get() is None


def test_exit_after_return_does_not_raise():
    """__return__ pops this call's storage, so a later __exit__ finds none.

    The core-context helpers went through the strict BaseWrappingContext.get, and in __exit__ the
    _rasp_active() call sits outside the try, so a TypeError escaped to the caller.
    """
    import urllib.request

    context = _SsrfOpenerDirectorOpen(urllib.request.OpenerDirector.open)
    _ScopedRaspContext.__enter__(context)
    context.__return__(object())

    context.__exit__(ValueError, ValueError("boom"), None)


@pytest.mark.parametrize(
    "path",
    [
        "/real/path?q=1",
        # A "://" in the query must not be mistaken for an absolute URL.
        "/real/path?next=http://example.test/",
    ],
)
def test_downstream_ssrf_address_keeps_the_host_under_the_httplib_contrib(path):
    """The address must carry a host: an enclosing republish can shadow it with the bare path.

    A wrapping context is always innermost, so it always sees whatever the httplib integration
    republished. See APPSEC-70046 for the republish itself.
    """
    unpatch_common_modules()
    import http.client

    from ddtrace.appsec import _asm_request_context as arc
    from ddtrace.contrib.internal.httplib.patch import patch as httplib_patch
    from ddtrace.contrib.internal.httplib.patch import unpatch as httplib_unpatch

    seen = []
    httplib_unpatch()
    # _wrap_request only routes through the appsec wrapper, which is what republishes full_url,
    # when both flags are on. Without them the republish never happens and this is vacuous.
    was_asm, was_ep = asm_config._asm_enabled, asm_config._ep_enabled
    asm_config._asm_enabled = asm_config._ep_enabled = True
    try:
        httplib_patch()
        patch_common_modules()
        env = mock.Mock(downstream_requests=0)
        with (
            _downstream_url(f"http://127.0.0.1:1{path}"),
            mock.patch.object(cmp, "get_rasp_capability", return_value=True),
            mock.patch.object(cmp, "get_active_asm_context", return_value=env),
            # The shared wrapt wrapper resolves these through a deferred import.
            mock.patch.object(arc, "_get_asm_context", return_value=env),
            mock.patch.object(arc, "should_analyze_body_response", return_value=False),
            mock.patch.object(arc, "call_waf_callback", return_value=None),
            mock.patch.object(
                cmp,
                "call_waf_callback",
                side_effect=lambda addresses=None, **kwargs: seen.append(
                    (addresses or {}).get(EXPLOIT_PREVENTION.ADDRESS.SSRF)
                )
                and None,
            ),
        ):
            conn = http.client.HTTPConnection("127.0.0.1", 1, timeout=1)
            with contextlib.suppress(Exception):
                conn.request("GET", path)
    finally:
        asm_config._asm_enabled, asm_config._ep_enabled = was_asm, was_ep
        unpatch_common_modules()
        with contextlib.suppress(Exception):
            httplib_unpatch()

    addresses = [address for address in seen if address is not None]
    assert addresses, "no downstream request was inspected"
    assert addresses[-1] == f"http://127.0.0.1:1{path}", addresses


@pytest.mark.parametrize(
    "host, port, secure, expected",
    [
        ("127.0.0.1", 8080, False, "http://127.0.0.1:8080/p?q=1"),
        ("example.com", None, False, "http://example.com/p?q=1"),
        ("example.com", None, True, "https://example.com/p?q=1"),
        # http.client stores IPv6 literals unbracketed, and an unbracketed authority does not parse.
        ("::1", 8080, False, "http://[::1]:8080/p?q=1"),
        ("[::1]", None, False, "http://[::1]/p?q=1"),
        # A bare IPv6 literal with no port must be bracketed by the caller: http.client itself
        # parses "::1" as host ":" port 1, long before we see it.
        ("[::1]", None, True, "https://[::1]/p?q=1"),
    ],
)
def test_absolute_downstream_url(host, port, secure, expected):
    import http.client
    from urllib.parse import urlparse

    connection_cls = http.client.HTTPSConnection if secure else http.client.HTTPConnection
    connection = connection_cls(host, port) if port is not None else connection_cls(host)

    url = cmp._absolute_downstream_url(connection, "/p?q=1")

    assert url == expected
    # The point of the address is the host, so it has to survive parsing.
    assert urlparse(url).hostname == host.strip("[]")


@pytest.mark.parametrize(
    "tunnel_host, tunnel_port, expected",
    [
        ("127.0.0.1", 8443, "https://127.0.0.1:8443/p?q=1"),
        ("dest.test", None, "https://dest.test/p?q=1"),
    ],
)
def test_absolute_downstream_url_follows_a_connect_tunnel(tunnel_host, tunnel_port, expected):
    """host/port hold the proxy for a tunnelled request; the destination is the tunnel target."""
    import http.client

    connection = http.client.HTTPSConnection("proxy.example", 8080)
    if tunnel_port is None:
        connection.set_tunnel(tunnel_host)
    else:
        connection.set_tunnel(tunnel_host, tunnel_port)

    assert cmp._absolute_downstream_url(connection, "/p?q=1") == expected


@pytest.mark.parametrize(
    "url, carries_host",
    [
        ("http://127.0.0.1:1/real/path?q=1", True),
        ("//example.test/path", True),
        ("/path", False),
        # The shape of an SSRF payload: a substring test for "://" would call this absolute and
        # skip host reconstruction on exactly the requests worth inspecting.
        ("/path?next=http://example.test/", False),
        ("/redir?u=https://evil.test/x&v=http://b.test", False),
    ],
)
def test_carries_a_host(url, carries_host):
    assert cmp._carries_a_host(url) is carries_host


def test_webbrowser_open_inspects_the_url_and_not_the_new_argument():
    """webbrowser.open is open(url, new=0, autoraise=True).

    The shared wrapt shim read the second positional argument, so RASP inspected `new` and the
    hook never had a URL at all. A block in __enter__ also keeps this test from launching a browser.
    """
    import webbrowser

    from ddtrace.appsec._contrib.webbrowser import patch as wb

    unpatch_common_modules()
    seen = []
    try:
        patch_common_modules()
        with (
            mock.patch.object(wb, "get_rasp_capability", return_value=True),
            mock.patch.object(wb, "get_active_asm_context", return_value=mock.Mock()),
            mock.patch.object(wb, "open_rasp_subcontext_scope"),
            mock.patch.object(wb, "get_blocked", return_value={"status_code": 403}),
            mock.patch.object(
                wb,
                "call_waf_callback",
                side_effect=lambda addresses=None, **kwargs: seen.append(addresses) or _blocking_waf_result(),
            ),
        ):
            with pytest.raises(BlockingException) as raised:
                webbrowser.open("http://127.0.0.1:1/probe", 2)
    finally:
        unpatch_common_modules()

    assert seen == [{EXPLOIT_PREVENTION.ADDRESS.SSRF: "http://127.0.0.1:1/probe"}]
    assert raised.value.args[3] == "http://127.0.0.1:1/probe"


def test_webbrowser_open_is_wrapped_with_a_context_not_wrapt():
    """A wrapt wrapper would put a frame of ours in the traceback of any error passing through."""
    import webbrowser

    from ddtrace.appsec._contrib.webbrowser.patch import _SsrfWebbrowserOpen

    unpatch_common_modules()
    try:
        patch_common_modules()
        assert _SsrfWebbrowserOpen.is_wrapped(webbrowser.open)
        assert not isinstance(webbrowser.open, FunctionWrapper)

        # Re-patching must stay a no-op rather than registering the context twice.
        patch_common_modules()
        assert _SsrfWebbrowserOpen.is_wrapped(webbrowser.open)
    finally:
        unpatch_common_modules()

    assert not _SsrfWebbrowserOpen.is_wrapped(webbrowser.open)


def test_each_webbrowser_call_gets_its_own_rasp_subcontext():
    import webbrowser

    from ddtrace.appsec._asm_request_context import _RASP_SUBCONTEXT
    from ddtrace.appsec._contrib.webbrowser import patch as wb

    unpatch_common_modules()
    holders = []
    try:
        patch_common_modules()
        with (
            mock.patch.object(wb, "get_rasp_capability", return_value=True),
            mock.patch.object(wb, "get_active_asm_context", return_value=mock.Mock()),
            mock.patch.object(
                wb,
                "call_waf_callback",
                side_effect=lambda addresses=None, **kwargs: holders.append(core.find_item(_RASP_SUBCONTEXT)),
            ),
        ):
            webbrowser.open("http://127.0.0.1:1/one")
            webbrowser.open("http://127.0.0.1:1/two")
    finally:
        unpatch_common_modules()

    assert len(holders) == 2, holders
    assert all(holder is not None for holder in holders)
    assert holders[0] is not holders[1], "both calls shared one subcontext"


def _request_with_requests(url):
    import requests

    requests.get(url, timeout=5)


def _request_with_urllib(url):
    import urllib.request

    urllib.request.urlopen(url, timeout=5).read()


@pytest.mark.parametrize("nested_request", [_request_with_requests, _request_with_urllib])
def test_a_request_made_from_a_requests_hook_gets_its_own_rasp_subcontext(nested_request):
    """libddwaf does not report a rule twice in one subcontext, so sharing would hide the nested match."""
    import requests

    calls = []

    def record(addresses, rule_type=None, **kwargs):
        calls.append((rule_type, addresses.get(EXPLOIT_PREVENTION.ADDRESS.SSRF), core.find_item(_RASP_SUBCONTEXT)))

    def hook(response, **kwargs):
        if response.url.endswith("/outer"):
            nested_request(f"{base}/nested")

    unpatch_common_modules()
    try_wrap_function_wrapper("requests", "Session.request", cmp.wrapped_request_D8CB81E472AF98A2)
    try:
        patch_common_modules()
        with (
            local_http_server() as base,
            mock.patch.object(cmp, "get_rasp_capability", return_value=True),
            mock.patch.object(cmp, "_get_asm_context", return_value=mock.Mock()),
            mock.patch.object(cmp, "get_active_asm_context", return_value=mock.Mock(downstream_requests=0)),
            mock.patch.object(cmp, "should_analyze_body_response", return_value=False),
            mock.patch.object(cmp, "call_waf_callback", side_effect=record),
            requests.Session() as session,
        ):
            session.hooks["response"].append(hook)
            session.get(f"{base}/outer", timeout=5)
    finally:
        unpatch_common_modules()
        try_unwrap("requests", "Session.request")

    assert_nested_request_isolated(calls, f"{base}/nested")


def test_a_urllib3_pool_request_from_another_clients_hook_gets_its_own_rasp_subcontext():
    """urllib3 inherits only from the layers that drive it, so a bare pool call (the way botocore
    uses urllib3) made from an httpx hook is a separate request.
    """
    from urllib.parse import urlsplit

    import urllib3

    from ddtrace.appsec._asm_request_context import SsrfLayer
    from ddtrace.appsec._asm_request_context import open_rasp_subcontext_scope

    calls = []

    def record(addresses, rule_type=None, **kwargs):
        calls.append((rule_type, addresses.get(EXPLOIT_PREVENTION.ADDRESS.SSRF), core.find_item(_RASP_SUBCONTEXT)))

    unpatch_common_modules()
    try:
        patch_common_modules()
        with (
            local_http_server() as base,
            mock.patch.object(cmp, "get_rasp_capability", return_value=True),
            mock.patch.object(cmp, "get_active_asm_context", return_value=mock.Mock(downstream_requests=0)),
            mock.patch.object(cmp, "call_waf_callback", side_effect=record),
            # The request context of an httpx request whose hooks are running.
            core.context_with_data("test.httpx_hook"),
        ):
            open_rasp_subcontext_scope(SsrfLayer.HTTPX, inherit_from=())
            httpx_holder = core.find_item(_RASP_SUBCONTEXT)
            url = urlsplit(base)
            with urllib3.HTTPConnectionPool(url.hostname, url.port) as pool:
                pool.urlopen("GET", "/nested").read()
    finally:
        unpatch_common_modules()

    nested_holders = [holder for _, ssrf_url, holder in calls if ssrf_url == f"{base}/nested"]
    assert len(nested_holders) == 1, calls
    assert nested_holders[0] is not None, calls
    assert nested_holders[0] is not httpx_holder, calls


def test_a_custom_installed_opener_still_publishes_the_url():
    """install_opener takes any object with an open method, so OpenerDirector.open can be bypassed.

    These hooks publish full_url for the http.client hook to inspect; without one on urlopen a
    custom opener leaves it unpublished and the downstream request goes uninspected.
    """
    import urllib.request

    seen = []

    class CustomOpener(urllib.request.OpenerDirector):
        def open(self, fullurl, data=None, timeout=None):
            seen.append(core.find_item("full_url"))
            raise OSError("stop here, the point is what was published")

    unpatch_common_modules()
    previous = urllib.request._opener
    try:
        patch_common_modules()
        urllib.request.install_opener(CustomOpener())
        with (
            mock.patch.object(cmp, "get_rasp_capability", return_value=True),
            mock.patch.object(cmp, "get_active_asm_context", return_value=mock.Mock(downstream_requests=0)),
        ):
            with pytest.raises(OSError):
                urllib.request.urlopen("http://127.0.0.1:1/custom")
    finally:
        urllib.request._opener = previous
        unpatch_common_modules()

    assert seen == ["http://127.0.0.1:1/custom"], seen


def test_urlopen_publishes_the_url_only_once():
    """Both hooks are installed, so the inner one must stand down when nested.

    Two nested url_open_analysis contexts would mean the outgoing request is inspected twice.
    """
    import urllib.request

    unpatch_common_modules()
    opened = []
    original = _ScopedRaspContext._open_core_context

    def recording_open(self, name, **kwargs):
        opened.append(kwargs.get("full_url"))
        return original(self, name, **kwargs)

    try:
        patch_common_modules()
        with (
            mock.patch.object(cmp, "get_rasp_capability", return_value=True),
            mock.patch.object(cmp, "get_active_asm_context", return_value=mock.Mock(downstream_requests=0)),
            mock.patch.object(_ScopedRaspContext, "_open_core_context", recording_open),
        ):
            with contextlib.suppress(Exception):
                urllib.request.urlopen("http://127.0.0.1:1/once", timeout=1)
    finally:
        unpatch_common_modules()

    assert opened == ["http://127.0.0.1:1/once"], opened


def test_a_rewriting_opener_publishes_the_url_it_actually_requests():
    """A custom opener may rewrite the URL before delegating to the base open.

    Deduplicating on "some enclosing scope published something" would suppress the inner call and
    leave the http.client hook inspecting the stale outer URL, letting the real destination pass.
    """
    import urllib.request

    published = []
    original = _ScopedRaspContext._open_core_context

    def recording_open(self, name, **kwargs):
        published.append(kwargs.get("full_url"))
        return original(self, name, **kwargs)

    class RewritingOpener(urllib.request.OpenerDirector):
        def open(self, fullurl, data=None, timeout=None):
            # Rewrite, then delegate to the instrumented base implementation.
            return urllib.request.OpenerDirector.open(self, "http://127.0.0.1:1/rewritten", data, timeout)

    unpatch_common_modules()
    previous = urllib.request._opener
    try:
        patch_common_modules()
        urllib.request.install_opener(RewritingOpener())
        with (
            mock.patch.object(cmp, "get_rasp_capability", return_value=True),
            mock.patch.object(cmp, "get_active_asm_context", return_value=mock.Mock(downstream_requests=0)),
            mock.patch.object(_ScopedRaspContext, "_open_core_context", recording_open),
        ):
            with contextlib.suppress(Exception):
                urllib.request.urlopen("http://127.0.0.1:1/original")
    finally:
        urllib.request._opener = previous
        unpatch_common_modules()

    assert "http://127.0.0.1:1/rewritten" in published, published


@pytest.mark.parametrize("httplib_enabled", [False, True])
def test_a_redirect_publishes_the_redirected_url(httplib_enabled):
    """urllib follows a redirect by calling OpenerDirector.open again with the new URL.

    The deduplication must not suppress that hop: the redirect target is a different destination
    and has to be evaluated on its own. It works because the http.client hook discards full_url
    once it has consumed it, so the nested call no longer sees a matching URL.

    Both hops and the final response still share one subcontext, including when the httplib
    integration wraps http.client underneath urllib.
    """
    import urllib.request

    from ddtrace.contrib.internal.httplib.patch import patch as httplib_patch
    from ddtrace.contrib.internal.httplib.patch import unpatch as httplib_unpatch

    published = []
    calls = []
    original = _ScopedRaspContext._open_core_context

    def record(addresses, rule_type=None, **kwargs):
        calls.append((rule_type, core.find_item(_RASP_SUBCONTEXT)))

    def recording_open(self, name, **kwargs):
        published.append(kwargs.get("full_url"))
        return original(self, name, **kwargs)

    unpatch_common_modules()
    httplib_unpatch()
    try:
        if httplib_enabled:
            httplib_patch()
        patch_common_modules()
        with (
            local_http_server() as base,
            mock.patch.object(asm_config, "_asm_enabled", True),
            mock.patch.object(asm_config, "_ep_enabled", True),
            mock.patch.object(cmp, "get_rasp_capability", return_value=True),
            mock.patch.object(cmp, "_get_asm_context", return_value=mock.Mock()),
            mock.patch.object(cmp, "get_active_asm_context", return_value=mock.Mock(downstream_requests=0)),
            mock.patch.object(cmp, "should_analyze_body_response", return_value=False),
            mock.patch.object(cmp, "call_waf_callback", side_effect=record),
            mock.patch.object(_ScopedRaspContext, "_open_core_context", recording_open),
        ):
            with urllib.request.urlopen(f"{base}/source", timeout=5) as response:
                assert response.read() == b"{}"
    finally:
        unpatch_common_modules()
        httplib_unpatch()

    assert f"{base}/source" in published, published
    assert any(url and url.endswith("/target") for url in published), published
    assert {rule_type for rule_type, _ in calls} == {EXPLOIT_PREVENTION.TYPE.SSRF_REQ, EXPLOIT_PREVENTION.TYPE.SSRF_RES}
    holders = [holder for _, holder in calls]
    assert len(holders) >= 2 and holders[0] is not None
    assert all(holder is holders[0] for holder in holders)


def _v1_make_request(self, conn, method, url, timeout=None, chunked=False, **httplib_request_kw):
    """urllib3 v1: body and headers arrive in the **kwargs bag, not as named parameters."""
    return "called"


def _v2_make_request(self, conn, method, url, body=None, headers=None, retries=None, chunked=False):
    """urllib3 v2: named parameters."""
    return "called"


@pytest.mark.parametrize("target", [_v1_make_request, _v2_make_request])
def test_arg_reads_body_and_headers_on_both_urllib3_versions(target):
    """v1 declares _make_request with **httplib_request_kw, so a plain locals read finds nothing.

    Getting this wrong means DOWN_REQ_HEADERS and DOWN_REQ_BODY are silently empty on urllib3 1.x,
    which is still in the CI matrix.
    """
    seen = []

    class _Probe(_RaspContext):
        def __enter__(self):
            super().__enter__()
            seen.append((self._arg("method"), self._arg("body"), self._arg("headers", {})))
            return self

    context = _Probe(target)
    context.wrap()
    try:
        target(None, None, "POST", "/p", body='{"a": 1}', headers={"Content-Type": "application/json"})
    finally:
        context.unwrap()

    assert seen == [("POST", '{"a": 1}', {"Content-Type": "application/json"})]


def test_urllib3_hooks_are_wrapping_contexts_not_wrapt():
    """A wrapt wrapper would leave its frame in the traceback of any urllib3 error passing through."""
    pytest.importorskip("urllib3")
    import urllib3.connectionpool

    unpatch_common_modules()
    try:
        patch_common_modules()
        pool = urllib3.connectionpool.HTTPConnectionPool
        assert _SsrfUrllib3Urlopen.is_wrapped(pool.urlopen)
        assert _SsrfUrllib3MakeRequest.is_wrapped(pool._make_request)
        assert not isinstance(pool.urlopen, FunctionWrapper)
        assert not isinstance(pool._make_request, FunctionWrapper)
    finally:
        unpatch_common_modules()

    assert not _SsrfUrllib3Urlopen.is_wrapped(urllib3.connectionpool.HTTPConnectionPool.urlopen)


def test_the_urllib3_contrib_no_longer_installs_the_appsec_wrappers():
    """Both used to register the same wrappers on the same targets.

    wrapt deduplicated that by identity; a wrapping context lives in the bytecode and cannot be
    seen by that guard, so leaving the contrib install in place would call the WAF twice.
    """
    pytest.importorskip("urllib3")
    import urllib3.connectionpool

    from ddtrace.contrib.internal.urllib3 import patch as urllib3_contrib

    unpatch_common_modules()
    try:
        patch_common_modules()
        urllib3_contrib.patch()

        # The contrib still owns its tracing wrapper on urlopen, over our context.
        assert _SsrfUrllib3MakeRequest.is_wrapped(urllib3.connectionpool.HTTPConnectionPool._make_request)
        assert not isinstance(urllib3.connectionpool.HTTPConnectionPool._make_request, FunctionWrapper)
    finally:
        with contextlib.suppress(Exception):
            urllib3_contrib.unpatch()
        unpatch_common_modules()

    assert "appsec" not in pathlib.Path(urllib3_contrib.__file__).read_text()


def test_urllib3_traceback_frames_come_only_from_the_tracing_contrib():
    """The RASP hooks leave no frame of their own; urllib3 APM tracing still does.

    urllib3 APM tracing is off by default, so the default configuration is clean. This pins
    which side owns the residual frame so the release note cannot overstate the fix.
    """
    pytest.importorskip("urllib3")
    import traceback

    import urllib3

    from ddtrace.contrib.internal.urllib3 import patch as urllib3_contrib

    def failing_request():
        # Nothing listens on port 1, so this fails below our hooks. retries=False keeps the
        # original traceback instead of urllib3 re-raising a MaxRetryError.
        pool = urllib3.PoolManager(num_pools=1, retries=False)
        try:
            with pytest.raises(Exception) as raised:
                pool.request("GET", "http://127.0.0.1:1/", timeout=1)
        finally:
            pool.clear()
        return traceback.extract_tb(raised.value.__traceback__)

    unpatch_common_modules()
    try:
        patch_common_modules()
        frames = failing_request()
        assert not [f.filename for f in frames if "ddtrace" in f.filename]

        urllib3_contrib.patch()
        ours = [f for f in failing_request() if "ddtrace" in f.filename]
        assert ours, "expected the tracing contrib to own a frame"
        assert all("appsec" not in f.filename for f in ours), [f.filename for f in ours]
        assert "_wrap_urlopen" in [f.name for f in ours], [(f.filename, f.name) for f in ours]
    finally:
        with contextlib.suppress(Exception):
            urllib3_contrib.unpatch()
        unpatch_common_modules()


@contextlib.contextmanager
def _body_analysis_hook(ctx_cls, target):
    """Wrap target with ctx_cls inside a downstream request context that analyzes bodies."""
    ctx = ctx_cls(target)
    ctx.wrap()
    try:
        with (
            core.context_with_data("test.downstream_request", full_url="https://example.test/items", use_body=True),
            mock.patch.object(cmp, "get_rasp_capability", return_value=True),
            mock.patch.object(cmp, "get_active_asm_context", return_value=mock.Mock(downstream_requests=0)),
            mock.patch.object(cmp, "call_waf_callback", return_value=None) as call_waf,
        ):
            yield call_waf
    finally:
        ctx.unwrap()


def test_http_client_parses_json_body_with_any_content_type_casing():
    def fake_request(self, method, url, body=None, headers=None):
        return None

    with _body_analysis_hook(_SsrfHttpConnectionRequest, fake_request) as call_waf:
        fake_request(mock.Mock(), "POST", "/items", body='{"k": 1}', headers={"CONTENT-TYPE": "application/json"})

    assert call_waf.call_args.args[0]["DOWN_REQ_BODY"] == {"k": 1}


def test_urllib3_parses_json_body_with_any_content_type_casing():
    def fake_make_request(self, conn, method, url, body=None, headers=None):
        return None

    with _body_analysis_hook(_SsrfUrllib3MakeRequest, fake_make_request) as call_waf:
        fake_make_request(
            mock.Mock(),
            mock.Mock(),
            "POST",
            "/items",
            body='{"k": 2}',
            headers={"CONTENT-TYPE": "application/json; charset=utf-8"},
        )

    addresses = call_waf.call_args.args[0]
    assert addresses["DOWN_REQ_BODY"] == {"k": 2}


def test_parse_http_response_body_accepts_json_content_type_with_charset():
    payload = b'{"ok": true}'
    response = mock.Mock(
        length=len(payload),
        headers={"content-type": "Application/JSON; charset=utf-8"},
        read=lambda: payload,
    )
    assert cmp._parse_http_response_body(response) == {"ok": True}


@contextlib.contextmanager
def _chunked_stream_server(lines, gate_timeout=5.0):
    """Serve /stream as an event-gated chunked HTTP/1.1 stream and /json as a JSON response."""
    from http.server import BaseHTTPRequestHandler
    from http.server import ThreadingHTTPServer
    import threading

    gates = types.SimpleNamespace(
        allow_first_chunk=threading.Event(),
        allow_remaining_chunks=threading.Event(),
        first_chunk_sent=threading.Event(),
        stream_finished=threading.Event(),
    )

    class _Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):
            self.close_connection = True
            if self.path == "/json":
                body = b'{"hello": "world"}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("X-Test-Header", "buffered")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(body)
                self.wfile.flush()
                return

            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Transfer-Encoding", "chunked")
            self.send_header("X-Test-Header", "streamed")
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.flush()
            try:
                if not gates.allow_first_chunk.wait(timeout=gate_timeout):
                    return
                if lines:
                    first = lines[0]
                    self.wfile.write(f"{len(first):x}\r\n".encode("ascii") + first + b"\r\n")
                    self.wfile.flush()
                    gates.first_chunk_sent.set()
                if not gates.allow_remaining_chunks.wait(timeout=gate_timeout):
                    return
                for line in lines[1:]:
                    self.wfile.write(f"{len(line):x}\r\n".encode("ascii") + line + b"\r\n")
                    self.wfile.flush()
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
            except OSError:
                pass
            finally:
                gates.stream_finished.set()

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}", gates
    finally:
        gates.allow_first_chunk.set()
        gates.allow_remaining_chunks.set()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@contextlib.contextmanager
def _requests_downstream_body_analysis_context():
    """Enable requests RASP wrapping via the requests integration lifecycle with 100% body sampling."""
    from ddtrace.appsec._asm_request_context import UINT64_MAX
    from ddtrace.appsec._asm_request_context import DownstreamRequests
    from ddtrace.contrib.internal.requests.patch import patch as requests_patch
    from ddtrace.contrib.internal.requests.patch import unpatch as requests_unpatch

    calls = []

    def record(addresses, rule_type=None, **kwargs):
        calls.append((rule_type, dict(addresses)))

    env = mock.Mock(downstream_requests=0)
    unpatch_common_modules()
    requests_unpatch()
    try:
        patch_common_modules()
        with (
            mock.patch.object(asm_config, "_load_modules", True),
            mock.patch.object(asm_config, "_dr_sample_rate", 1.0),
            mock.patch.object(DownstreamRequests, "sampling_rate", int(1.0 * UINT64_MAX)),
            mock.patch.object(cmp, "get_rasp_capability", return_value=True),
            mock.patch.object(cmp, "_get_asm_context", return_value=env),
            mock.patch.object(cmp, "get_active_asm_context", return_value=env),
            mock.patch.object(cmp, "call_waf_callback", side_effect=record),
        ):
            requests_patch()
            yield calls
    finally:
        requests_unpatch()
        unpatch_common_modules()


@pytest.mark.parametrize("use_session_stream", [False, True])
def test_requests_streamed_response_is_not_drained_for_downstream_body_analysis(use_session_stream):
    """Streamed requests responses must not be read by downstream body inspection."""
    import requests

    lines = [b'{"line": 1}\n', b'{"line": 2}\n', b'{"line": 3}\n']
    with (
        _chunked_stream_server(lines) as (base, gates),
        _requests_downstream_body_analysis_context() as calls,
    ):
        with requests.Session() if use_session_stream else contextlib.nullcontext() as session:
            if use_session_stream:
                session.stream = True
                response_ctx = session.get(f"{base}/stream", timeout=5)
            else:
                response_ctx = requests.get(f"{base}/stream", stream=True, timeout=5)

            with response_ctx as response:
                assert not gates.first_chunk_sent.is_set(), "first chunk was read before get() returned"
                assert not gates.stream_finished.is_set(), "stream was drained before get() returned"
                assert response._content_consumed is False

                gates.allow_first_chunk.set()
                line_iter = response.iter_lines()
                first_line = next(line_iter)
                assert first_line == b'{"line": 1}'
                assert not gates.stream_finished.is_set(), "first line arrived only after stream ended"

                gates.allow_remaining_chunks.set()
                remaining_lines = list(line_iter)
                assert remaining_lines == [b'{"line": 2}', b'{"line": 3}']

        assert gates.stream_finished.wait(timeout=5)

    res_calls = [addresses for rule_type, addresses in calls if rule_type == EXPLOIT_PREVENTION.TYPE.SSRF_RES]
    assert len(res_calls) == 1, calls
    assert res_calls[0]["DOWN_RES_STATUS"] == "200"
    assert res_calls[0]["DOWN_RES_HEADERS"]["Content-Type"] == "application/json"
    assert res_calls[0]["DOWN_RES_HEADERS"]["X-Test-Header"] == "streamed"
    assert "DOWN_RES_BODY" not in res_calls[0]


def test_requests_non_streamed_json_response_sends_down_res_body():
    """Non-streamed JSON responses must still pass DOWN_RES_BODY to the WAF."""
    import requests

    with (
        _chunked_stream_server([]) as (base, _),
        _requests_downstream_body_analysis_context() as calls,
    ):
        response = requests.get(f"{base}/json", timeout=5)
        assert response.status_code == 200
        assert response.json() == {"hello": "world"}

    res_calls = [addresses for rule_type, addresses in calls if rule_type == EXPLOIT_PREVENTION.TYPE.SSRF_RES]
    assert len(res_calls) == 1, calls
    assert res_calls[0]["DOWN_RES_STATUS"] == "200"
    assert res_calls[0]["DOWN_RES_HEADERS"]["Content-Type"] == "application/json"
    assert res_calls[0]["DOWN_RES_HEADERS"]["X-Test-Header"] == "buffered"
    assert res_calls[0]["DOWN_RES_BODY"] == {"hello": "world"}
