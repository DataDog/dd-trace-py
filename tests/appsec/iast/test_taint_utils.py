from collections import defaultdict
import sys

import pytest

from ddtrace.appsec._iast import _taint_utils as taint_utils
from ddtrace.appsec._iast._iast_env import _get_iast_env
from ddtrace.appsec._iast._iast_request_context_base import _iast_finish_request
from ddtrace.appsec._iast._iast_request_context_base import _iast_start_request
from ddtrace.appsec._iast._overhead_control_engine import oce
from ddtrace.appsec._iast._patch_modules import WrapFunctonsForIAST
from ddtrace.appsec._iast._patches.json_tainting import patched_json_encoder_default
from ddtrace.appsec._iast._taint_tracking import OriginType
from ddtrace.appsec._iast._taint_tracking import Source
from ddtrace.appsec._iast._taint_tracking import TaintRange
from ddtrace.appsec._iast._taint_tracking import VulnerabilityType
from ddtrace.appsec._iast._taint_tracking import _taint_objects
from ddtrace.appsec._iast._taint_tracking import origin_to_str
from ddtrace.appsec._iast._taint_tracking._taint_objects import taint_pyobject
from ddtrace.appsec._iast._taint_tracking._taint_objects import taint_pyobject_with_ranges
from ddtrace.appsec._iast._taint_tracking._taint_objects_base import get_tainted_ranges
from ddtrace.appsec._iast._taint_tracking._taint_objects_base import is_pyobject_tainted
from ddtrace.appsec._iast._taint_utils import LazyTaintDict
from ddtrace.appsec._iast._taint_utils import LazyTaintList
from ddtrace.appsec._iast.secure_marks.base import add_secure_mark
from ddtrace.appsec._iast.taint_sinks.unvalidated_redirect import UnvalidatedRedirect


@pytest.fixture
def lazy_taint_json_patch():
    iast_funcs = WrapFunctonsForIAST()

    iast_funcs.wrap_function("json.encoder", "JSONEncoder.default", patched_json_encoder_default)
    iast_funcs.wrap_function("simplejson.encoder", "JSONEncoder.default", patched_json_encoder_default)
    iast_funcs.patch()
    yield
    iast_funcs.testing_unpatch()


def test_tainted_types(iast_context_defaults):
    tainted = taint_pyobject(
        pyobject="hello", source_name="request_body", source_value="hello", source_origin=OriginType.PARAMETER
    )
    assert is_pyobject_tainted(tainted)

    tainted = taint_pyobject(
        pyobject=b"hello", source_name="request_body", source_value="hello", source_origin=OriginType.PARAMETER
    )
    assert is_pyobject_tainted(tainted)

    tainted = taint_pyobject(
        bytearray("hello", encoding="utf-8"),
        source_name="request_body",
        source_value="hello",
        source_origin=OriginType.PARAMETER,
    )
    assert is_pyobject_tainted(tainted)

    # Not tainted as string is empty
    not_tainted = taint_pyobject(
        "", source_name="request_body", source_value="hello", source_origin=OriginType.PARAMETER
    )
    assert not is_pyobject_tainted(not_tainted)

    # Not tainted as not text type
    not_tainted = taint_pyobject(
        123456, source_name="request_body", source_value="hello", source_origin=OriginType.PARAMETER
    )
    assert not is_pyobject_tainted(not_tainted)

    # Not tainted as not text type
    not_tainted = taint_pyobject(
        1234.56, source_name="request_body", source_value="hello", source_origin=OriginType.PARAMETER
    )
    assert not is_pyobject_tainted(not_tainted)

    # Not tainted as not text type
    not_tainted = taint_pyobject(
        {"a": "1", "b": 2}, source_name="request_body", source_value="hello", source_origin=OriginType.PARAMETER
    )
    assert not is_pyobject_tainted(not_tainted)

    # Not tainted as not text type
    not_tainted = taint_pyobject(
        ["a", "1", "b", 2], source_name="request_body", source_value="hello", source_origin=OriginType.PARAMETER
    )
    assert not is_pyobject_tainted(not_tainted)


def test_tainted_getitem(iast_context_defaults):
    knights = {"gallahad": "".join(("the pure", "")), "robin": "".join(("the brave", "")), "not string": 1}
    tainted_knights = LazyTaintDict(
        {"gallahad": "".join(("the pure", "")), "robin": "".join(("the brave", "")), "not string": 1},
        origins=(OriginType.PARAMETER, OriginType.PARAMETER),
    )

    # Strings are tainted, but integers are not
    assert is_pyobject_tainted(tainted_knights["gallahad"])
    assert not is_pyobject_tainted(tainted_knights["not string"])

    # Regular dict is not affected
    assert not is_pyobject_tainted(knights["gallahad"])

    # KeyError is raised if the key is not found
    with pytest.raises(KeyError):
        knights["arthur"]
    with pytest.raises(KeyError):
        tainted_knights["arthur"]


def test_tainted_get(iast_context_defaults):
    knights = {"gallahad": "".join(("the pure", "")), "robin": "".join(("the brave", "")), "not string": 1}
    tainted_knights = LazyTaintDict(
        {"gallahad": "".join(("the pure", "")), "robin": "".join(("the brave", "")), "not string": 1},
        origins=(OriginType.PARAMETER, OriginType.PARAMETER),
    )

    # Not-existing key returns None or default
    arthur = knights.get("arthur")
    assert arthur is None
    arthur = tainted_knights.get("arthur")
    assert arthur is None
    arthur = tainted_knights.get("arthur", "default")
    assert arthur == "default"
    assert not is_pyobject_tainted(arthur)

    # Integers are not tainted
    not_string = tainted_knights.get("not string")
    assert not is_pyobject_tainted(not_string)

    # String-like values are tainted
    tainted_robin = tainted_knights.get("robin")
    assert tainted_robin is not None
    assert is_pyobject_tainted(tainted_robin)

    # Regular dict is not affected
    robin = knights.get("robin")
    assert not is_pyobject_tainted(robin)


def test_tainted_items(iast_context_defaults):
    knights = {"gallahad": "".join(("the pure", "")), "robin": "".join(("the brave", ""))}
    tainted_knights = LazyTaintDict(
        {"gallahad": "".join(("the pure", "")), "robin": "".join(("the brave", ""))},
        origins=(OriginType.PARAMETER, OriginType.PARAMETER),
    )

    # Keys and values are tainted if string-like
    for k, v in tainted_knights.items():
        assert is_pyobject_tainted(k)
        assert is_pyobject_tainted(v)

    # Regular dict is not affected
    for k, v in knights.items():
        assert not is_pyobject_tainted(k)
        assert not is_pyobject_tainted(v)


def test_tainted_keys_and_values(iast_context_defaults):
    knights = {"gallahad": "".join(("the pure", "")), "robin": "".join(("the brave", ""))}
    tainted_knights = LazyTaintDict(
        {"gallahad": "".join(("the pure", "")), "robin": "".join(("the brave", ""))},
        origins=(OriginType.PARAMETER, OriginType.PARAMETER),
    )

    # Keys are tainted if string-like
    for k in tainted_knights.keys():
        assert is_pyobject_tainted(k)

    # Values are tainted if string-like
    for v in tainted_knights.values():
        assert is_pyobject_tainted(v)

    # Regular dict is not affected
    for v in knights.values():
        assert not is_pyobject_tainted(v)


def test_recursivity(iast_context_defaults):
    tainted_dict = LazyTaintDict(
        {
            "tr_key_001": ["tr_val_001", "tr_val_002", "tr_val_003", {"tr_key_005": "tr_val_004"}],
            "tr_key_002": {"tr_key_003": {"tr_key_004": "tr_val_005"}},
        },
        origins=(OriginType.PARAMETER, OriginType.PARAMETER),
    )

    def check_taint(v):
        if isinstance(v, str):
            assert is_pyobject_tainted(v)
        elif isinstance(v, dict):
            for k, ev in v.items():
                assert is_pyobject_tainted(k)
                check_taint(ev)
        elif isinstance(v, list):
            for ev in v:
                check_taint(ev)

    check_taint(tainted_dict)


def test_lazy_taint_in_place_operators(iast_context_defaults):
    origins = (OriginType.PARAMETER, OriginType.PARAMETER)

    tainted_list = LazyTaintList(["".join(("first", ""))], origins=origins)
    original_list = tainted_list
    tainted_list += ["".join(("second", ""))]
    assert tainted_list is original_list
    assert tainted_list == ["first", "second"]
    assert is_pyobject_tainted(tainted_list[1])

    tainted_list *= 2
    assert tainted_list is original_list
    assert tainted_list == ["first", "second", "first", "second"]

    tainted_dict = LazyTaintDict({"first": "".join(("value", ""))}, origins=origins)
    original_dict = tainted_dict
    tainted_dict |= {"second": "".join(("other", ""))}
    assert tainted_dict is original_dict
    assert tainted_dict == {"first": "value", "second": "other"}
    assert is_pyobject_tainted(tainted_dict["second"])


def test_lazy_taint_proxy_operations(iast_context_defaults):
    origins = (OriginType.PARAMETER_NAME, OriginType.PARAMETER)

    class _Index:
        def __init__(self, value: int) -> None:
            self._value = value

        def __index__(self) -> int:
            return self._value

    backing = ["".join(("a", "")), "".join(("b", "")), "".join(("a", ""))]
    first = LazyTaintList(backing, origins=origins)
    rewrapped = LazyTaintList(first, origins=origins)
    assert rewrapped._obj is backing

    other = LazyTaintList(["a", "b", "c"], origins=origins)
    assert first == rewrapped
    assert not (first != rewrapped)
    assert first != other
    assert first < other
    assert first <= rewrapped
    assert other > first
    assert other >= first

    assert first[_Index(1)] == "b"
    assert first.count("a") == 2
    assert first.index("a", _Index(1), _Index(3)) == 2

    first += LazyTaintList(["".join(("d", ""))], origins=origins)
    assert first[-1] == "d"
    assert is_pyobject_tainted(first[-1])

    dict_a = LazyTaintDict({"first": "".join(("one", ""))}, origins=origins)
    dict_b = LazyTaintDict({"first": "one"}, origins=origins)
    dict_c = LazyTaintDict({"second": "".join(("two", ""))}, origins=origins)
    assert dict_a == dict_b
    assert dict_a != dict_c
    dict_a |= dict_c
    assert dict_a == {"first": "one", "second": "two"}

    default_val = dict_a.setdefault("third", "".join(("three", "")))
    assert default_val == "three"
    assert is_pyobject_tainted(default_val)

    plain = LazyTaintDict.fromkeys(["k1", "k2"], "v")
    assert type(plain) is dict
    assert plain == {"k1": "v", "k2": "v"}


def test_lazy_taint_dict_reversed(iast_context_defaults):
    tainted_dict = LazyTaintDict(
        {"first": "".join(("value", "")), "second": "".join(("other", ""))},
        origins=(OriginType.PARAMETER, OriginType.PARAMETER),
    )

    keys = list(reversed(tainted_dict))
    assert keys == ["second", "first"]
    assert all(is_pyobject_tainted(k) for k in keys)


def test_lazy_taint_dict_pop_sources(iast_context_defaults):
    tainted_dict = LazyTaintDict(
        {"first": "".join(("value", "")), "second": "".join(("other", "")), "third": "".join(("present", ""))},
        origins=(OriginType.PARAMETER_NAME, OriginType.PARAMETER),
    )

    # The popped value is attributed to its key, as with get().
    value = tainted_dict.pop("first")
    (value_range,) = get_tainted_ranges(value)
    assert value_range.source.name == "first"
    assert value_range.source.origin == OriginType.PARAMETER

    # A present key with a default still returns a value tainted with the key source.
    present_value = tainted_dict.pop("third", "".join(("unused", "")))
    (present_range,) = get_tainted_ranges(present_value)
    assert present_range.source.name == "third"
    assert present_range.source.origin == OriginType.PARAMETER

    # Caller-supplied defaults on miss are returned unchanged and untainted, as with get().
    default = "".join(("fallback", ""))
    missed = tainted_dict.pop("missing", default)
    assert missed is default
    assert not is_pyobject_tainted(missed)

    # The popped key carries the key origin, as with keys().
    key, value = tainted_dict.popitem()
    (key_range,) = get_tainted_ranges(key)
    assert key_range.source.name == "second"
    assert key_range.source.origin == OriginType.PARAMETER_NAME
    (value_range,) = get_tainted_ranges(value)
    assert value_range.source.name == "second"
    assert value_range.source.origin == OriginType.PARAMETER

    # Key normalization must not invoke overridden methods on builtin subclasses.
    class _HostileStr(str):
        def encode(self, *args, **kwargs):
            raise RuntimeError("should not be called")

    hostile_key = _HostileStr("sub")
    hostile_val = LazyTaintDict(
        {hostile_key: "".join(("val", ""))},
        origins=(OriginType.PARAMETER_NAME, OriginType.PARAMETER),
    ).pop(hostile_key)
    assert get_tainted_ranges(hostile_val)[0].source.name == "sub"


@pytest.mark.parametrize(
    ("key", "expected_name"),
    [
        ("café", "café"),
        (b"raw", "raw"),
        (OriginType.HEADER, origin_to_str(OriginType.HEADER)),
        (1, "1"),
        ("", origin_to_str(OriginType.PARAMETER)),
        ("\x00k", origin_to_str(OriginType.PARAMETER)),
        ("\ud800", origin_to_str(OriginType.PARAMETER)),
        (None, origin_to_str(OriginType.PARAMETER)),
    ],
)
def test_lazy_taint_dict_key_source_names(iast_context_defaults, key, expected_name):
    origins = (OriginType.PARAMETER_NAME, OriginType.PARAMETER)
    tainted_dict = LazyTaintDict({key: "".join(("value", ""))}, origins=origins)

    for value in (tainted_dict.get(key), tainted_dict.pop(key)):
        (value_range,) = get_tainted_ranges(value)
        assert value_range.source.name == expected_name
        assert value_range.source.origin == OriginType.PARAMETER

    nested = LazyTaintDict({key: ["".join(("item", ""))]}, origins=origins)
    (nested_range,) = get_tainted_ranges(nested[key][0])
    assert nested_range.source.name == expected_name
    assert nested_range.source.origin == OriginType.PARAMETER


def test_lazy_taint_reflected_operators(iast_context_defaults):
    origins = (OriginType.PARAMETER, OriginType.PARAMETER)

    tainted_list = LazyTaintList(["".join(("first", ""))], origins=origins)
    result = ["".join(("zero", ""))] + tainted_list
    assert isinstance(result, LazyTaintList)
    assert result == ["zero", "first"]
    assert is_pyobject_tainted(result[1])

    result = 2 * tainted_list
    assert isinstance(result, LazyTaintList)
    assert result == ["first", "first"]
    assert is_pyobject_tainted(result[1])

    tainted_dict = LazyTaintDict({"first": "".join(("value", ""))}, origins=origins)
    result = {"zero": "".join(("other", ""))} | tainted_dict
    assert isinstance(result, LazyTaintDict)
    assert result == {"zero": "other", "first": "value"}
    assert list(result.keys()) == ["zero", "first"]
    assert is_pyobject_tainted(result["first"])


def test_lazy_taint_list_sort_keyword_arguments(iast_context_defaults):
    tainted_list = LazyTaintList(
        ["".join(("bb", "")), "".join(("a", "")), "".join(("ccc", ""))],
        origins=(OriginType.PARAMETER, OriginType.PARAMETER),
    )

    # list.sort() only accepts keyword arguments, and key callbacks must receive lazily tainted elements.
    seen_tainted = []

    def sort_key(value):
        seen_tainted.append(is_pyobject_tainted(value))
        return len(value)

    assert tainted_list.sort(key=sort_key) is None
    assert seen_tainted == [True, True, True]
    assert tainted_list == ["a", "bb", "ccc"]

    tainted_list.sort(reverse=True)
    assert tainted_list == ["ccc", "bb", "a"]

    tainted_list.sort(key=None)
    assert tainted_list == ["a", "bb", "ccc"]

    tainted_list.sort(key=len, reverse=False)
    assert tainted_list == ["a", "bb", "ccc"]
    assert all(is_pyobject_tainted(value) for value in tainted_list)


def test_lazy_taint_list_sort_dict_elements_preserve_views_and_taint(iast_context_defaults):
    rows = LazyTaintList(
        [
            {"name": "".join(("second", "")), "extra": "".join(("x", ""))},
            {"name": "".join(("first", ""))},
        ],
        origins=(OriginType.PARAMETER_NAME, OriginType.PARAMETER),
    )

    # Sorting dicts by sized views such as len(row.keys()) must not raise TypeError.
    rows.sort(key=lambda row: len(row.keys()))
    assert [row["name"] for row in rows] == ["first", "second"]

    # Views on LazyTaintDict remain sized, reversible, reusable, and lazily tainted.
    first_row = rows[1]
    keys_view = first_row.keys()
    items_view = first_row.items()
    values_view = first_row.values()
    assert len(keys_view) == 2
    assert len(items_view) == 2
    assert len(values_view) == 2
    assert list(keys_view) == ["name", "extra"]
    assert list(keys_view) == ["name", "extra"]
    assert list(reversed(keys_view)) == ["extra", "name"]
    assert list(reversed(values_view)) == ["x", "second"]
    assert list(reversed(items_view)) == [("extra", "x"), ("name", "second")]
    assert keys_view == {"name", "extra"}
    assert ("name", "second") in items_view
    assert "not-a-pair" not in items_view
    assert "second" not in repr(keys_view)
    assert "name" in repr(keys_view)
    assert "name" not in repr(values_view)
    assert "second" in repr(values_view)
    assert all(is_pyobject_tainted(k) for k in keys_view)
    assert all(is_pyobject_tainted(v) for v in values_view)

    # Item membership checks must not invoke defaultdict.__missing__ or insert missing keys.
    backing = defaultdict(list)
    lazy_default = LazyTaintDict(backing, origins=(OriginType.PARAMETER_NAME, OriginType.PARAMETER))
    assert ("missing", []) not in lazy_default.items()
    assert len(backing) == 0
    assert "missing" not in backing

    # Item membership must stay consistent with items() when get() differs from __getitem__ (e.g. Django QueryDict).
    class _EmptyListMultiDict(dict):
        def get(self, key, default=None):
            val = super().get(key, default)
            return default if val == [] else val

    lazy_multidict = LazyTaintDict(
        _EmptyListMultiDict({"field": []}),
        origins=(OriginType.PARAMETER_NAME, OriginType.PARAMETER),
    )
    assert list(lazy_multidict.items()) == [("field", [])]
    assert ("field", []) in lazy_multidict.items()

    # Nested values accessed inside the sort key callback are lazily tainted.
    seen_nested_tainted = []

    def by_name(row):
        name = row["name"]
        seen_nested_tainted.append(is_pyobject_tainted(name))
        return name

    rows.sort(key=by_name, reverse=True)
    assert seen_nested_tainted == [True, True]
    assert [row["name"] for row in rows] == ["second", "first"]


@pytest.mark.usefixtures("lazy_taint_json_patch")
def test_json_encode_dict(iast_context_defaults):
    import json

    tainted_dict = LazyTaintDict(
        {
            "tr_key_001": ["tr_val_001", "tr_val_002", "tr_val_003", {"tr_key_005": "tr_val_004"}],
            "tr_key_002": {"tr_key_003": {"tr_key_004": "tr_val_005"}},
        },
        origins=(OriginType.PARAMETER, OriginType.PARAMETER),
    )

    assert json.dumps(tainted_dict) == (
        '{"tr_key_001": ["tr_val_001", "tr_val_002", "tr_val_003", '
        '{"tr_key_005": "tr_val_004"}], "tr_key_002": {"tr_key_003": {"tr_key_004": "tr_val_005"}}}'
    )


@pytest.mark.usefixtures("lazy_taint_json_patch")
def test_json_encode_list(iast_context_defaults):
    import json

    tainted_list = LazyTaintList(
        ["tr_val_001", "tr_val_002", "tr_val_003", {"tr_key_005": "tr_val_004"}],
        origins=(OriginType.PARAMETER, OriginType.PARAMETER),
    )

    assert json.dumps(tainted_list) == '["tr_val_001", "tr_val_002", "tr_val_003", {"tr_key_005": "tr_val_004"}]'


@pytest.mark.usefixtures("lazy_taint_json_patch")
def test_simplejson_encode_dict(iast_context_defaults):
    import simplejson as json

    tainted_dict = LazyTaintDict(
        {
            "tr_key_001": ["tr_val_001", "tr_val_002", "tr_val_003", {"tr_key_005": "tr_val_004"}],
            "tr_key_002": {"tr_key_003": {"tr_key_004": "tr_val_005"}},
        },
        origins=(OriginType.PARAMETER, OriginType.PARAMETER),
    )

    assert json.dumps(tainted_dict) == (
        '{"tr_key_001": ["tr_val_001", "tr_val_002", "tr_val_003", '
        '{"tr_key_005": "tr_val_004"}], "tr_key_002": {"tr_key_003": {"tr_key_004": "tr_val_005"}}}'
    )


@pytest.mark.usefixtures("lazy_taint_json_patch")
def test_simplejson_encode_list(iast_context_defaults):
    import simplejson as json

    tainted_list = LazyTaintList(
        ["tr_val_001", "tr_val_002", "tr_val_003", {"tr_key_005": "tr_val_004"}],
        origins=(OriginType.PARAMETER, OriginType.PARAMETER),
    )

    assert json.dumps(tainted_list) == '["tr_val_001", "tr_val_002", "tr_val_003", {"tr_key_005": "tr_val_004"}]'


@pytest.mark.parametrize("container", [list, tuple])
@pytest.mark.parametrize("key", ["value", 1])
def test_taint_structure(iast_context_defaults, mapping_factory, container, key):
    from ddtrace.appsec._iast._taint_utils import taint_structure

    original = mapping_factory(key=container([mapping_factory({key: "foo"})]))
    tainted = taint_structure(original, OriginType.PARAMETER_NAME, OriginType.PARAMETER)
    assert tainted == original
    assert type(tainted) is type(tainted["key"][0]) is mapping_factory
    assert type(tainted["key"]) is container
    assert is_pyobject_tainted(next(iter(tainted)))
    assert get_tainted_ranges(next(iter(tainted)))[0].source.origin == OriginType.PARAMETER_NAME
    assert is_pyobject_tainted(tainted["key"][0][key])
    source = get_tainted_ranges(tainted["key"][0][key])[0].source
    assert (source.name, source.origin) == (str(key), OriginType.PARAMETER)


@pytest.mark.parametrize("text_type", [str, bytes, bytearray])
def test_taint_structure_lazy_text_is_tainted_not_wrapped(iast_context_defaults, text_type):
    # A source such as Flask's Request.get_data returns text, not a container: it must not become a list proxy.
    value = text_type(b"request body") if text_type is not str else "request body"
    eager = taint_utils._taint_structure_eager(value, OriginType.BODY, OriginType.BODY, override_pyobject_tainted=True)
    lazy = taint_utils._taint_structure_lazy(value, OriginType.BODY, OriginType.BODY, override_pyobject_tainted=True)

    assert type(lazy) is text_type
    assert lazy == value
    assert is_pyobject_tainted(lazy)
    eager_source = get_tainted_ranges(eager)[0].source
    lazy_source = get_tainted_ranges(lazy)[0].source
    assert (lazy_source.name, lazy_source.origin) == (eager_source.name, eager_source.origin)


@pytest.mark.parametrize("value", [None, 0, 42, 1.5, True, False, object()])
def test_taint_structure_lazy_returns_scalars_unchanged(iast_context_defaults, value):
    # A JSON body such as `42` or `true` reaches the source wrappers as a scalar, which must pass through untouched.
    result = taint_utils._taint_structure_lazy(value, OriginType.BODY, OriginType.BODY, override_pyobject_tainted=True)
    assert result is value


def _fresh_source_value(payload, text_type):
    if text_type is str:
        return payload.decode()
    return memoryview(payload).tobytes()


@pytest.mark.parametrize("structure_kind", ["eager", "lazy_dict", "lazy_list"])
@pytest.mark.parametrize("text_type", [str, bytes])
@pytest.mark.parametrize("reuse_address", [False, True])
def test_taint_structure_unretained_secure_source(iast_context_defaults, structure_kind, text_type, reuse_address):
    payload = b"https://example.invalid/a-request-value-that-was-never-validated"
    source = Source("location", payload.decode(), OriginType.PARAMETER)
    for _ in range(10000):
        value = _fresh_source_value(payload, text_type)
        # Propagated ranges do not establish ownership of a source object.
        assert taint_pyobject_with_ranges(value, [TaintRange(0, len(value), source)])
        add_secure_mark(value, [VulnerabilityType.UNVALIDATED_REDIRECT])
        if not reuse_address:
            replacement = value
            break
        address = id(value)
        del value
        replacement = _fresh_source_value(payload, text_type)
        if id(replacement) == address:
            break
        replacement = None
    else:
        pytest.skip("The allocator did not reuse the freed object's address")

    assert get_tainted_ranges(replacement)[0].has_secure_mark(VulnerabilityType.UNVALIDATED_REDIRECT)
    origins = (OriginType.PARAMETER_NAME, OriginType.PARAMETER)
    if structure_kind == "eager":
        result = taint_utils.taint_structure({"location": replacement}, *origins, override_pyobject_tainted=True)[
            "location"
        ]
    elif structure_kind == "lazy_dict":
        result = LazyTaintDict({"location": replacement}, origins=origins, override_pyobject_tainted=True)["location"]
    else:
        result = LazyTaintList([replacement], origins=origins, override_pyobject_tainted=True, source_name="location")[
            0
        ]

    assert result == replacement
    assert result is not replacement
    assert not get_tainted_ranges(result)[0].has_secure_mark(VulnerabilityType.UNVALIDATED_REDIRECT)
    assert UnvalidatedRedirect.is_tainted_pyobject(result)


@pytest.mark.parametrize("text_type", [str, bytes])
@pytest.mark.parametrize("matching_span", [False, True])
def test_taint_source_identity_released_at_request_end(iast_context_defaults, text_type, matching_span):
    payload = b"source objects must not outlive their request"
    value = taint_pyobject(_fresh_source_value(payload, text_type), "location", payload.decode(), OriginType.PARAMETER)
    env = _get_iast_env()
    assert env.iast_taint_source_objects[id(value)] is value
    references = sys.getrefcount(value)

    _iast_finish_request(env.span if matching_span else object(), shoud_update_global_vulnerability_limit=False)

    assert not env.iast_taint_source_objects
    assert sys.getrefcount(value) == references - 1


def test_taint_source_identity_released_when_request_rejected(iast_context_defaults, monkeypatch):
    value = taint_pyobject("retained request source", "location", "retained request source", OriginType.PARAMETER)
    env = _get_iast_env()
    references = sys.getrefcount(value)
    monkeypatch.setattr(oce, "acquire_request", lambda span: False)

    _iast_start_request()

    assert not env.iast_taint_source_objects
    assert sys.getrefcount(value) == references - 1


def test_taint_failure_does_not_establish_source_identity(iast_context_defaults, monkeypatch):
    value = _fresh_source_value(b"source tainting did not succeed", str)
    monkeypatch.setattr(_taint_objects, "_taint_pyobject_base", lambda *args: value)

    assert taint_pyobject(value, "location", value, OriginType.PARAMETER) is value
    assert id(value) not in _get_iast_env().iast_taint_source_objects


def test_taint_override_without_request_environment(iast_context_defaults, monkeypatch):
    value = taint_pyobject("request source", "location", "request source", OriginType.PARAMETER)
    add_secure_mark(value, [VulnerabilityType.UNVALIDATED_REDIRECT])
    monkeypatch.setattr(taint_utils, "_get_iast_env", lambda: None)

    result = taint_utils.taint_structure(
        {"location": value}, OriginType.PARAMETER_NAME, OriginType.PARAMETER, override_pyobject_tainted=True
    )["location"]

    assert result is not value
    assert UnvalidatedRedirect.is_tainted_pyobject(result)


@pytest.mark.parametrize("structure_kind", ["eager", "lazy_dict", "lazy_list"])
@pytest.mark.parametrize("override", [False, True])
@pytest.mark.parametrize("text_type", [str, bytes, bytearray])
@pytest.mark.parametrize("difference", [None, "origin", "name", "value", "start", "length", "multiple"])
def test_taint_structure_source_override(iast_context_defaults, structure_kind, override, text_type, difference):
    from ddtrace.appsec._iast._taint_tracking import Source
    from ddtrace.appsec._iast._taint_tracking import TaintRange
    from ddtrace.appsec._iast._taint_tracking import VulnerabilityType
    from ddtrace.appsec._iast._taint_tracking._taint_objects import taint_pyobject_with_ranges
    from ddtrace.appsec._iast._taint_tracking._taint_objects_base import get_tainted_ranges
    from ddtrace.appsec._iast._taint_utils import taint_structure
    from ddtrace.appsec._iast.secure_marks.base import add_secure_mark

    text = "http://dummy.location.com"
    source_name = "previous" if difference == "name" else "location"
    source_value = "previous value" if difference == "value" else text
    source_origin = OriginType.BODY if difference == "origin" else OriginType.PARAMETER
    value = taint_pyobject(
        text if text_type is str else text_type(text, "utf-8"),
        source_name=source_name,
        source_value=source_value,
        source_origin=source_origin,
    )
    source = Source(source_name, source_value, source_origin)
    start = 1 if difference == "start" else 0
    length = len(value) - 1 if difference in ("start", "length") else len(value)
    ranges = [TaintRange(start, length, source)]
    if difference == "multiple":
        ranges = [TaintRange(0, 7, source), TaintRange(7, len(value) - 7, source)]
    taint_pyobject_with_ranges(value, ranges)
    add_secure_mark(value, [VulnerabilityType.UNVALIDATED_REDIRECT])

    if structure_kind == "eager":
        result = taint_structure(
            {"location": value}, OriginType.PARAMETER_NAME, OriginType.PARAMETER, override_pyobject_tainted=override
        )["location"]
    elif structure_kind == "lazy_dict":
        result = LazyTaintDict(
            {"location": value},
            origins=(OriginType.PARAMETER_NAME, OriginType.PARAMETER),
            override_pyobject_tainted=override,
        )["location"]
    else:
        result = LazyTaintList(
            [value],
            origins=(OriginType.PARAMETER_NAME, OriginType.PARAMETER),
            override_pyobject_tainted=override,
            source_name="location",
        )[0]

    result_ranges = get_tainted_ranges(result)
    if override and (difference is not None or text_type is bytearray):
        assert len(result_ranges) == 1
        taint_range = result_ranges[0]
        assert taint_range.start == 0
        assert taint_range.length == len(value)
        assert taint_range.source.name == "location"
        assert taint_range.source.value == text
        assert taint_range.source.origin == OriginType.PARAMETER
        assert not taint_range.has_secure_mark(VulnerabilityType.UNVALIDATED_REDIRECT)
    else:
        assert result is value
        assert len(result_ranges) == len(ranges)
        for actual, expected in zip(result_ranges, ranges):
            assert actual.start == expected.start
            assert actual.length == expected.length
            assert actual.source == expected.source
            assert actual.has_secure_mark(VulnerabilityType.UNVALIDATED_REDIRECT) == (text_type is not bytearray)


@pytest.mark.parametrize("structure_kind", ["eager", "lazy_dict", "lazy_list"])
@pytest.mark.parametrize("text_type", [str, bytes])
def test_taint_structure_undecodable_source_value(iast_context_defaults, monkeypatch, structure_kind, text_type):
    from ddtrace.appsec._iast._taint_tracking import VulnerabilityType
    from ddtrace.appsec._iast._taint_tracking._native import reset_source_truncation_cache
    from ddtrace.appsec._iast._taint_tracking._taint_objects_base import get_tainted_ranges
    from ddtrace.appsec._iast._taint_utils import taint_structure
    from ddtrace.appsec._iast.secure_marks.base import add_secure_mark

    # Exercise the native default, instead of the fixture's increased truncation limit.
    monkeypatch.delenv("DD_IAST_TRUNCATION_MAX_VALUE_LENGTH", raising=False)
    reset_source_truncation_cache()
    text = "€" * 84
    value = taint_pyobject(
        text if text_type is str else text.encode("utf-8"),
        source_name="location",
        source_value=text,
        source_origin=OriginType.PARAMETER,
    )
    with pytest.raises(UnicodeDecodeError):
        _ = get_tainted_ranges(value)[0].source.value
    add_secure_mark(value, [VulnerabilityType.UNVALIDATED_REDIRECT])
    added = "field added after the first callback"
    assert not is_pyobject_tainted(added)

    if structure_kind == "eager":
        result = taint_structure(
            {"location": value, "added": added},
            OriginType.PARAMETER_NAME,
            OriginType.PARAMETER,
            override_pyobject_tainted=True,
        )
        first, second = result["location"], result["added"]
    elif structure_kind == "lazy_dict":
        result = LazyTaintDict(
            {"location": value, "added": added},
            origins=(OriginType.PARAMETER_NAME, OriginType.PARAMETER),
            override_pyobject_tainted=True,
        )
        first, second = result["location"], result["added"]
    else:
        result = LazyTaintList(
            [value, added],
            origins=(OriginType.PARAMETER_NAME, OriginType.PARAMETER),
            override_pyobject_tainted=True,
            source_name="location",
        )
        first, second = result[0], result[1]

    # Traversal must still reach newly added fields after the undecodable source.
    assert is_pyobject_tainted(second)
    assert second == added
    assert first == value
    assert first is not value
    for item, name in ((first, "location"), (second, "location" if structure_kind == "lazy_list" else "added")):
        ranges = get_tainted_ranges(item)
        assert len(ranges) == 1
        assert ranges[0].start == 0
        assert ranges[0].length == len(item)
        assert ranges[0].source.origin == OriginType.PARAMETER
        assert ranges[0].source.name == name
        assert not ranges[0].has_secure_mark(VulnerabilityType.UNVALIDATED_REDIRECT)
