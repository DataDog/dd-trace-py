from functools import partial
import sys
from time import sleep
from unittest import mock

import pytest

from ddtrace.internal.utils import ArgumentError
from ddtrace.internal.utils import get_argument_value
from ddtrace.internal.utils import set_argument_value
from ddtrace.internal.utils import time
from ddtrace.internal.utils.cache import IdentityWeakKeyDictionary
from ddtrace.internal.utils.cache import cached
from ddtrace.internal.utils.cache import cachedmethod
from ddtrace.internal.utils.cache import callonce
from ddtrace.internal.utils.formats import asbool
from ddtrace.internal.utils.formats import flatten_key_value
from ddtrace.internal.utils.formats import is_sequence
from ddtrace.internal.utils.formats import parse_tags_str
from ddtrace.internal.utils.http import url_origin
from ddtrace.internal.utils.http import w3c_get_dd_list_member
from ddtrace.internal.utils.importlib import func_name
from ddtrace.trace import Context


def test_asbool():
    # ensure the value is properly cast
    assert asbool("True")
    assert asbool("true")
    assert asbool("1")
    assert not asbool("False")
    assert not asbool("false")
    assert not asbool(None)
    assert not asbool("")
    assert asbool(True)
    assert not asbool(False)


_LOG_ERROR_MALFORMED_TAG = "Malformed tag in tag pair '%s' from tag string '%s'."
_LOG_ERROR_MALFORMED_TAG_STRING = "Malformed tag string with tags not separated by comma or space '%s'."
_LOG_ERROR_FAIL_SEPARATOR = (
    "Failed to find separator for tag string: '%s'.\n"
    "Tag strings must be comma or space separated:\n"
    "  key1:value1,key2:value2\n"
    "  key1:value1 key2:value2"
)


@pytest.mark.parametrize(
    "tag_str,expected_tags",
    [
        ("key1:value1,key2:value2", {"key1": "value1", "key2": "value2"}),
        ("key1:value1 key2:value2", {"key1": "value1", "key2": "value2"}),
        ("env:test aKey:aVal bKey:bVal cKey:", {"env": "test", "aKey": "aVal", "bKey": "bVal", "cKey": ""}),
        ("env:test,aKey:aVal,bKey:bVal,cKey:", {"env": "test", "aKey": "aVal", "bKey": "bVal", "cKey": ""}),
        ("env:test,aKey:aVal bKey:bVal cKey:", {"env": "test", "aKey": "aVal bKey:bVal cKey:"}),
        ("env:test     bKey :bVal dKey: dVal cKey:", {"env": "test", "bKey": "", "dKey": "", "dVal": "", "cKey": ""}),
        ("env :test, aKey : aVal bKey:bVal cKey:", {"env": "test", "aKey": "aVal bKey:bVal cKey:"}),
        ("env:keyWithA:Semicolon bKey:bVal cKey", {"env": "keyWithA:Semicolon", "bKey": "bVal", "cKey": ""}),
        ("env:keyWith:  , ,   Lots:Of:Semicolons ", {"env": "keyWith:", "Lots": "Of:Semicolons"}),
        ("a:b,c,d", {"a": "b", "c": "", "d": ""}),
        ("a,1", {"a": "", "1": ""}),
        ("a:b:c:d", {"a": "b:c:d"}),
        ("hash:asd url:https://github.com/foo/bar", dict(hash="asd", url="https://github.com/foo/bar")),
    ],
)
def test_parse_env_tags(tag_str, expected_tags):
    assert parse_tags_str(tag_str) == expected_tags, tag_str


@pytest.mark.parametrize(
    "tag_str,sep,expected_tags",
    [
        # No comma anywhere: auto-detection would fall back to whitespace and split "Bearer <token>".
        # An explicit "," separator keeps it as a single value.
        ("Authorization:Bearer abc123xyz", ",", {"Authorization": "Bearer abc123xyz"}),
        # Explicit " " separator forces a whitespace split even though a comma is present.
        ("a:b,c bKey:bVal", " ", {"a": "b,c", "bKey": "bVal"}),
    ],
)
def test_parse_env_tags_explicit_sep(tag_str, sep, expected_tags):
    assert parse_tags_str(tag_str, sep=sep) == expected_tags, tag_str


@pytest.mark.parametrize(
    "key,value,expected",
    [
        ("a", "1", {"a": "1"}),
        ("a", set("0"), {"a.0": "0"}),
        ("a", frozenset("0"), {"a.0": "0"}),
        ("a", ["0", "1", "2", "3"], {"a.0": "0", "a.1": "1", "a.2": "2", "a.3": "3"}),
        ("a", ("0", "1", "2", "3"), {"a.0": "0", "a.1": "1", "a.2": "2", "a.3": "3"}),
        (
            "a",
            ["0", {"1"}, ("2",), ["3", "4", ["5"]]],
            {"a.0": "0", "a.1.0": "1", "a.2.0": "2", "a.3.0": "3", "a.3.1": "4", "a.3.2.0": "5"},
        ),
    ],
)
def test_flatten_key_value_pairs(key, value, expected):
    assert flatten_key_value(key, value) == expected


@pytest.mark.parametrize(
    "value,expected",
    [
        (("0", "1"), True),
        (["0", "1"], True),
        ({"0", "1"}, True),
        (frozenset(["0", "1"]), True),
        ("123", False),
        ({"a": "1"}, False),
    ],
)
def test_is_sequence(value, expected):
    assert is_sequence(value) == expected


def test_no_states():
    watch = time.StopWatch()
    with pytest.raises(RuntimeError):
        watch.stop()


def test_start_stop():
    watch = time.StopWatch()
    watch.start()
    watch.stop()


def test_start_stop_elapsed():
    watch = time.StopWatch()
    watch.start()
    watch.stop()
    e = watch.elapsed()
    assert e > 0
    watch.start()
    assert watch.elapsed() != e


def test_restart_resumes_elapsed():
    watch = time.StopWatch()
    with mock.patch.object(time.Time, "monotonic", side_effect=[10.0, 11.0, 20.0, 23.0, 24.0]):
        watch.start()
        watch.stop()
        assert watch.elapsed() == 1.0
        watch.start()
        # Running again: measured against the clock, not the previous stop time
        assert watch.elapsed() == 3.0
        watch.stop()


def test_context_manager_reuse():
    watch = time.StopWatch()
    with mock.patch.object(time.Time, "monotonic", side_effect=[10.0, 11.0, 20.0, 22.0]):
        with watch:
            pass
        assert watch.elapsed() == 1.0
        with watch:
            pass
        assert watch.elapsed() == 2.0


def test_no_elapsed():
    watch = time.StopWatch()
    with pytest.raises(RuntimeError):
        watch.elapsed()


def test_elapsed():
    watch = time.StopWatch()
    watch.start()
    watch.stop()
    assert watch.elapsed() > 0


def test_context_manager():
    with time.StopWatch() as watch:
        pass
    assert watch.elapsed() > 0


class SomethingCallable:
    """
    A dummy class that implements __call__().
    """

    value = 42

    def __call__(self):
        return "something"

    def me(self):
        return self

    @staticmethod
    def add(a, b):
        return a + b

    @classmethod
    def answer(cls):
        return cls.value


def some_function():
    """
    A function doing nothing.
    """
    return "nothing"


def minus(a, b):
    return a - b


minus_two = partial(minus, b=2)  # partial funcs need special handling (no module)

# disabling flake8 test below, yes, declaring a func like this is bad, we know
plus_three = lambda x: x + 3  # noqa: E731


class TestContrib:
    """
    Ensure that contrib utility functions handles corner cases
    """

    def test_func_name(self):
        # check that func_name works on anything callable, not only funcs.
        assert "nothing" == some_function()
        assert "tests.internal.test_utils.some_function" == func_name(some_function)

        f = SomethingCallable()
        assert "something" == f()
        assert "tests.internal.test_utils.SomethingCallable" == func_name(f)

        assert f == f.me()
        assert "tests.internal.test_utils.me" == func_name(f.me)
        assert 3 == f.add(1, 2)
        assert "tests.internal.test_utils.add" == func_name(f.add)
        assert 42 == f.answer()
        assert "tests.internal.test_utils.answer" == func_name(f.answer)

        assert "tests.internal.test_utils.minus" == func_name(minus)
        assert 5 == minus_two(7)
        if sys.version_info >= (3, 10, 0):
            assert "functools.partial" == func_name(minus_two)
        else:
            assert "partial" == func_name(minus_two)
        assert 10 == plus_three(7)
        assert "tests.internal.test_utils.<lambda>" == func_name(plus_three)


@pytest.mark.parametrize(
    "args,kwargs,pos,kw,expected",
    [
        ([], {"foo": 42, "bar": "snafu"}, 0, "foo", 42),
        ([], {"foo": 42, "bar": "snafu"}, 1, "bar", "snafu"),
        ([42], {"bar": "snafu"}, 0, "foo", 42),
        ([42, "snafu"], {}, 1, "bar", "snafu"),
    ],
)
def test_infer_arg_value_hit(args, kwargs, pos, kw, expected):
    assert get_argument_value(args, kwargs, pos, kw) == expected


@pytest.mark.parametrize(
    "args,kwargs,pos,kw",
    [
        ([], {}, 0, "foo"),
        ([], {}, 1, "bar"),
    ],
)
def test_infer_arg_value_miss(args, kwargs, pos, kw):
    with pytest.raises(ArgumentError) as e:
        get_argument_value(args, kwargs, pos, kw)
        assert e.value == "%s (at position %d)" % (kw, pos)


@pytest.mark.parametrize(
    "args,kwargs,pos,kw,new_value",
    [
        ((), {"foo": 42, "bar": "snafu"}, 0, "foo", 4442),
        ((), {"foo": 42, "bar": "snafu"}, 1, "bar", "new_snafu"),
        ((42,), {"bar": "snafu"}, 0, "foo", 442),
        ((42, "snafu"), {}, 1, "bar", "snafu_new"),
    ],
)
def test_set_argument_value(args, kwargs, pos, kw, new_value):
    new_args, new_kwargs = set_argument_value(args, kwargs, pos, kw, new_value)

    if kw in kwargs:
        assert new_kwargs[kw] == new_value
    else:
        assert new_args[pos] == new_value


@pytest.mark.parametrize(
    "args,kwargs,pos,kw,value",
    [
        ([], {}, 0, "foo", "val"),
        ([], {}, 1, "bar", "val"),
    ],
)
def test_set_invalid_argument_value(args, kwargs, pos, kw, value):
    with pytest.raises(ArgumentError) as e:
        set_argument_value(args, kwargs, pos, kw, value)
        assert e.value == "%s (at position %d) is invalid" % (kw, pos)


def cached_test_recipe(expensive, cheap, witness, cache_size):
    assert cheap("Foo") == expensive("Foo")
    assert cheap("Foo") == expensive("Foo")

    witness.assert_called_with("Foo")
    assert witness.call_count == 1

    cheap.cache_clear()

    for i in range(cache_size >> 1):
        cheap("Foo%d" % i)

    assert witness.call_count == 1 + (cache_size >> 1)

    for i in range(cache_size):
        cheap("Foo%d" % i)

    assert witness.call_count == 1 + cache_size


def test_cached():
    witness = mock.Mock()
    cache_size = 128

    def expensive(key):
        return key[::-1].lower()

    @cached(cache_size)
    def cheap(key):
        witness(key)
        return expensive(key)

    cached_test_recipe(expensive, cheap, witness, cache_size)


def test_cachedmethod():
    witness = mock.Mock()
    cache_size = 128

    def expensive(key):
        return key[::-1].lower()

    class Foo:
        @cachedmethod(cache_size)
        def cheap(self, key):
            witness(key)
            return expensive(key)

    cached_test_recipe(expensive, Foo().cheap, witness, cache_size)


i = 0


def test_callonce():
    global i
    i = 0

    @callonce
    def callmeonce():
        global i
        i += 1
        return i

    @callonce
    def the_answer():
        return 42

    assert all(callmeonce() == 1 for _ in range(10))
    assert the_answer() == 42


def test_callonce_exc():
    global i
    i = 0

    @callonce
    def callmeonce():
        global i
        i += 1
        raise ValueError(i)

    def unwrap_exc():
        try:
            callmeonce()
        except ValueError as exc:
            return str(exc)

    assert all(unwrap_exc() == "1" for _ in range(10))


def test_callonce_signature():
    with pytest.raises(ValueError):

        @callonce
        def _(a):
            pass

    with pytest.raises(ValueError):

        @callonce
        def _(b=None):
            pass

    with pytest.raises(ValueError):

        @callonce
        def _(*args, **kwargs):
            pass

    with pytest.raises(ValueError):

        @callonce
        def _(**kwargs):
            pass

    with pytest.raises(ValueError):

        @callonce
        def _(a, b=None, *args, **kwargs):
            pass

    with pytest.raises(ValueError):

        @callonce
        def _():
            yield 42


def test_identity_weak_key_dictionary_never_hashes_keys():
    class Meta(type):
        def __hash__(cls):
            raise AssertionError("key hashed")

        def __eq__(cls, other):
            raise AssertionError("key compared")

    class Unhashable(metaclass=Meta):
        pass

    d = IdentityWeakKeyDictionary()
    d[Unhashable] = 42

    assert Unhashable in d
    assert d[Unhashable] == 42
    assert d.get(Unhashable) == 42
    assert list(d) == [Unhashable]
    assert len(d) == 1


def test_identity_weak_key_dictionary_distinguishes_equal_keys():
    code = compile("x = 1", "<test>", "exec")
    clone = code.replace()
    assert code == clone and code is not clone

    d = IdentityWeakKeyDictionary()
    d[code] = "original"
    d[clone] = "clone"

    assert d[code] == "original"
    assert d[clone] == "clone"
    assert len(d) == 2


def test_identity_weak_key_dictionary_missing_keys():
    class Key:
        pass

    key = Key()
    d = IdentityWeakKeyDictionary()

    assert key not in d
    assert d.get(key) is None
    assert d.get(key, 1) == 1
    assert d.pop(key, 2) == 2
    with pytest.raises(KeyError):
        d[key]
    with pytest.raises(KeyError):
        del d[key]
    with pytest.raises(KeyError):
        d.pop(key)

    d[key] = 3
    assert d.pop(key) == 3
    assert key not in d


def test_identity_weak_key_dictionary_drops_collected_keys():
    import gc

    class Key:
        pass

    removed = []
    d = IdentityWeakKeyDictionary(on_remove=lambda: removed.append(True))

    key = Key()
    d[key] = "value"
    del key
    gc.collect()

    assert len(d) == 0
    assert removed == [True]


def test_identity_weak_key_dictionary_stale_callback_keeps_new_entry():
    import gc

    class Key:
        pass

    removed = []
    d = IdentityWeakKeyDictionary(on_remove=lambda: removed.append(True))

    key = Key()
    d[key] = "old"
    stale_ref = d._data[id(key)][0]
    # Overwrite the slot, then fire the callback of the replaced weakref by hand,
    # as would happen if the old key died after its id was reused.
    d[key] = "new"
    d._make_remove(id(key))(stale_ref)

    assert d[key] == "new"
    assert removed == []

    del key, stale_ref
    gc.collect()
    assert len(d) == 0
    assert removed == [True]


def test_identity_weak_key_dictionary_clear():
    class Key:
        pass

    removed = []
    d = IdentityWeakKeyDictionary(on_remove=lambda: removed.append(True))
    keys = [Key() for _ in range(3)]
    for k in keys:
        d[k] = None

    d.clear()
    del keys

    assert len(d) == 0
    assert list(d) == []
    assert removed == []


@pytest.mark.parametrize(
    "context, expected_strs",
    [
        (
            Context(
                trace_id=1234,
                sampling_priority=2,
                dd_origin="synthetics",
                meta={
                    "_dd.p.unk": "-4",
                    "_dd.p.unknown": "baz64",
                },
            ),
            ["s:2", "o:synthetics", "t.unk:-4", "t.unknown:baz64"],
        ),
        (
            Context(
                trace_id=1234,
                sampling_priority=2,
                dd_origin="synthetics",
                meta={
                    # we should not propagate _dd.propagation_error, since it does not start with _dd.p.
                    "_dd.propagation_error": "-4",
                    "_dd.p.unknown": "baz64",
                },
            ),
            ["s:2", "o:synthetics", "t.unknown:baz64"],
        ),
        (
            Context(
                trace_id=1234,
                sampling_priority=2,
                dd_origin="synthetics",
                meta={
                    "_dd.p.unk": "-4",
                    "_dd.p.unknown": "baz64",
                    "no_add": "is_not_added",
                },
            ),
            ["s:2", "o:synthetics", "t.unk:-4", "t.unknown:baz64"],
        ),
        (
            Context(
                trace_id=1234,
                sampling_priority=2,
                dd_origin="synthetics",
                meta={
                    "_dd.p.256_char": "".join(["a" for i in range(256)]),
                    "_dd.p.unknown": "baz64",
                },
            ),
            ["s:2", "o:synthetics", "t.unknown:baz64"],
        ),
        (  # for key replace ",", "=", and characters outside the ASCII range 0x20 to 0x7E with _
            # for value replace ",", ";", and characters outside the ASCII range 0x20 to 0x7E with _
            Context(
                trace_id=1234,
                sampling_priority=2,
                dd_origin="synthetics",
                meta={
                    "_dd.p.unk": "-4",
                    "_dd.p.unknown": "baz64",
                    "_dd.p.¢": ";4",
                    # colons are allowed in tag values
                    "_dd.p.u¢,": "b:,¢a",
                },
            ),
            ["s:2", "o:synthetics", "t.unk:-4", "t.unknown:baz64", "t._:_4", "t.u__:b:__a"],
        ),
        (
            Context(
                trace_id=1234,
                sampling_priority=0,
                dd_origin="synthetics",
                meta={
                    "_dd.p.unk": "-4",
                    "_dd.p.unknown": "baz64",
                },
            ),
            ["s:0", "o:synthetics", "t.unk:-4", "t.unknown:baz64"],
        ),
        (
            Context(
                trace_id=1234,
                sampling_priority=2,
                dd_origin="syn=",
                meta={
                    "_dd.p.unk": "-4~",
                    "_dd.p.unknown": "baz64",
                },
            ),
            ["s:2", "o:syn~", "t.unk:-4_", "t.unknown:baz64"],
        ),
    ],
    ids=[
        "basic",
        "does_not_add_propagation_error",
        "does_not_add_non_prefixed_tags",
        "does_not_add_more_than_256_char",
        "char_replacement",
        "sampling_priority_0",
        "value_tilda_and_equals_sign_replacement",
    ],
)
# since we are looping through a dict, we can't predict the order of some of the tags
# therefore we test by looping through a list of tags we expect to be in the dd list member str
def test_w3c_get_dd_list_member(context, expected_strs):
    for tag in expected_strs:
        assert tag in w3c_get_dd_list_member(context)


def test_hourglass_init():
    """Test that we get the full duration on initialization."""
    with time.HourGlass(1) as hg, time.StopWatch() as sw:
        while hg.trickling():
            sleep(0.1)
    assert sw.elapsed() > 0.9


@pytest.mark.skip(reason="FIXME: There are precision issues with HourGlass and/or StopWatch")
def test_hourglass_turn():
    with time.HourGlass(1) as hg, time.StopWatch() as sw:
        # We let 100ms trickle down before turning.
        sleep(0.1)
        hg.turn()
        while hg.trickling():
            sleep(0.01)
        # Check that only another 100ms trickle down after turning.
        assert sw.elapsed() < 0.3

        # Now turn again and check that we get the full duration on top of the
        # previous duration.
        hg.turn()
        while hg.trickling():
            sleep(0.1)
        assert sw.elapsed() > 1.1


def test_hourglass_sorting():
    """Test that we can sort hourglasses."""
    sorted(time.HourGlass(1) for _ in range(100))


@pytest.mark.parametrize(
    "url,expected",
    [
        ("https://mcp.example.com/mcp", "https://mcp.example.com"),
        ("HTTPS://MCP.Example.COM:443/Mcp/", "https://mcp.example.com"),
        ("http://mcp.example.com:80/sse", "http://mcp.example.com"),
        ("http://mcp.example.com:8080/sse", "http://mcp.example.com:8080"),
        ("https://user:secret@mcp.example.com/mcp?token=abc#frag", "https://mcp.example.com"),
        ("https://mcp.example.com/api/mcp/s/s3cr3t-t0ken/mcp", "https://mcp.example.com"),
        ("https://mcp.example.com/mcp;params?q=1", "https://mcp.example.com"),
        ("http://[::1]:9000/mcp", "http://[::1]:9000"),
        ("https://mcp.example.com", "https://mcp.example.com"),
        ("https://mcp.example.com:notaport/mcp", None),
        ("/relative/path", None),
        ("not a url", None),
        ("", None),
    ],
)
def test_url_origin(url, expected):
    assert url_origin(url) == expected


def test_iscoroutinefunction():
    import asyncio
    import warnings

    from ddtrace.internal.utils import iscoroutinefunction

    async def async_fn():
        pass

    def sync_fn():
        pass

    class AsyncClass:
        async def method(self):
            pass

    class SyncClass:
        def method(self):
            pass

    legacy_marker = getattr(getattr(asyncio, "coroutines", None), "_is_coroutine", None)

    def legacy_fn():
        pass

    if legacy_marker is not None:
        legacy_fn._is_coroutine = legacy_marker
    else:
        legacy_fn._is_coroutine = True

    with warnings.catch_warnings(record=True) as recorded_warnings:
        warnings.simplefilter("always")

        assert iscoroutinefunction(async_fn) is True
        assert iscoroutinefunction(sync_fn) is False
        assert iscoroutinefunction(legacy_fn) is True
        assert iscoroutinefunction(AsyncClass().method) is True
        assert iscoroutinefunction(SyncClass().method) is False
        assert iscoroutinefunction(partial(async_fn)) is True
        assert iscoroutinefunction(partial(sync_fn)) is False

        marked_partial = partial(sync_fn)
        if legacy_marker is not None:
            marked_partial._is_coroutine = legacy_marker
        else:
            marked_partial._is_coroutine = True
        assert iscoroutinefunction(marked_partial) is True

        deprecation_warnings = [w for w in recorded_warnings if issubclass(w.category, DeprecationWarning)]
        assert not deprecation_warnings, f"Unexpected deprecation warnings: {deprecation_warnings}"


def test_iscoroutinefunction_after_bootstrap_unload():
    import warnings

    from ddtrace.internal.utils import iscoroutinefunction

    # Simulate bootstrap module unloading (cleanup_loaded_modules removes asyncio/inspect
    # while ddtrace.internal.utils remains loaded), followed by app re-importing them.
    targets = ("asyncio", "inspect")
    saved = {
        name: mod
        for name, mod in list(sys.modules.items())
        if name in targets or name.startswith(("asyncio.", "inspect."))
    }
    for name in saved:
        sys.modules.pop(name, None)

    try:
        fresh_asyncio = __import__("asyncio")
        fresh_inspect = __import__("inspect")

        legacy_marker = getattr(getattr(fresh_asyncio, "coroutines", None), "_is_coroutine", None)
        if legacy_marker is not None:

            def legacy_wrapper(scope, receive, send):
                pass

            legacy_wrapper._is_coroutine = legacy_marker
            assert iscoroutinefunction(legacy_wrapper) is True

        if hasattr(fresh_inspect, "markcoroutinefunction"):
            marked_wrapper = fresh_inspect.markcoroutinefunction(lambda scope, receive, send: None)
            with warnings.catch_warnings(record=True) as recorded_warnings:
                warnings.simplefilter("always")
                assert iscoroutinefunction(marked_wrapper) is True
                deprecation_warnings = [w for w in recorded_warnings if issubclass(w.category, DeprecationWarning)]
                assert not deprecation_warnings
    finally:
        for name in list(sys.modules):
            if name in targets or name.startswith(("asyncio.", "inspect.")):
                sys.modules.pop(name, None)
        sys.modules.update(saved)
