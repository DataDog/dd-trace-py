import builtins
import sys

from hypothesis import given
from hypothesis import strategies as st
import pytest
from requests.structures import CaseInsensitiveDict

from ddtrace.appsec._ddwaf.ddwaf_types import DDWAF_DEPTH_NO_LIMIT
from ddtrace.appsec._ddwaf.ddwaf_types import DDWAF_NO_LIMIT
from ddtrace.appsec._ddwaf.ddwaf_types import DDWAF_OBJ_MAX_CAPACITY
from ddtrace.appsec._ddwaf.ddwaf_types import _observator
from ddtrace.appsec._ddwaf.ddwaf_types import ddwaf_object


SCALAR_OBJECTS = st.one_of(st.none(), st.booleans(), st.integers(), st.floats(), st.characters())

PYTHON_OBJECTS = st.recursive(
    base=SCALAR_OBJECTS,
    extend=lambda inner: st.lists(inner) | st.dictionaries(SCALAR_OBJECTS, inner),
)

WRAPPER_KWARGS = dict(
    max_objects=st.integers(min_value=0, max_value=(1 << 63) - 1),
)


@given(obj=PYTHON_OBJECTS, kwargs=st.fixed_dictionaries(WRAPPER_KWARGS))
def test_ddwaf_objects_wrapper(obj, kwargs):
    obj = ddwaf_object(obj, **kwargs)
    repr(obj)
    del obj


class _AnyObject:
    cst = "1048A9B04F0EDC"

    def __str__(self):
        return self.cst


@pytest.mark.parametrize(
    "obj, res",
    [
        (32, 32),
        (True, True),
        ("test", "test"),
        (b"test", "test"),
        (1.0, 1.0),
        ([1, 2], [1, 2]),
        ([1, "a", 3.14, -3], [1, "a", 3.14, -3]),
        ({"test": "truc"}, {"test": "truc"}),
        (None, None),
        (_AnyObject(), _AnyObject.cst),
        ((1 << 64) - 1, -1),  # integers are now on 64 signed bits into the waf
        ((1 << 63) - 1, (1 << 63) - 1),
        (float("inf"), float("inf")),
    ],
)
def test_small_objects(obj, res):
    dd_obj = ddwaf_object(obj)
    assert dd_obj.struct == res


@pytest.mark.parametrize(
    ["obj", "res"],
    [
        (CaseInsensitiveDict({"SomeHeader": "SomeValue"}), {"SomeHeader": "SomeValue"}),
        (range(1, 4), [1, 2, 3]),
        ((1, 2, 3), [1, 2, 3]),
    ]
    + (
        [pytest.param(builtins.frozendict({"test": "truc"}), {"test": "truc"}, id="frozendict")]
        if hasattr(builtins, "frozendict")
        else []
    ),
)
def test_mappings_and_sequences(obj, res):
    dd_obj = ddwaf_object(obj)
    assert dd_obj.struct == res


@pytest.mark.parametrize(
    "obj, res, trunc",
    [
        (324, 324, (None, None, None)),  # integers are no more formatted into strings by libddwaf and are not truncated
        (True, True, (None, None, None)),
        ("toast", "to", (5, None, None)),
        (b"toast", "to", (5, None, None)),
        (1.034, 1.034, (None, None, None)),
        ([1, 2], [1], (None, 2, None)),
        ({"toast": "touch", "tomato": "tommy"}, {"to": "to"}, (5, 2, None)),
        (None, None, (None, None, None)),
        (_AnyObject(), _AnyObject.cst[:2], (14, None, None)),
        ([[[1, 2], 3], 4], [[]], (None, 2, 20)),
        ([[1]], [[]], (None, None, 20)),  # emptied by the depth limit only: the size was not exceeded
        ([{"a": 1}], [{}], (None, None, 20)),
    ],
)
def test_limits(obj, res, trunc):
    # truncation of max_string_length takes the last C null byte into account
    obs = _observator()
    dd_obj = ddwaf_object(obj, observator=obs, max_objects=1, max_depth=1, max_string_length=2)
    assert dd_obj.struct == res
    assert (obs.string_length, obs.container_size, obs.container_depth) == trunc


class _Text(str):
    pass


def test_str_subclass_is_a_string():
    obs = _observator()
    dd_obj = ddwaf_object({"k": _Text("toast")}, observator=obs, max_string_length=2)
    assert dd_obj.struct == {"k": "to"}
    assert obs.string_length == 5


def test_str_subclass_key_is_kept():
    assert ddwaf_object({_Text("toast"): {_Text("nested"): "touch"}}).struct == {"toast": {"nested": "touch"}}


def test_str_subclass_key_is_truncated():
    obs = _observator()
    assert ddwaf_object({_Text("toast"): 1}, observator=obs, max_string_length=2).struct == {"to": 1}
    assert obs.string_length == 5


def test_non_text_keys_are_dropped():
    assert ddwaf_object({1: "toast", None: "touch", "a": 1}).struct == {"a": 1}


class _StrProxy:
    """Forwards to a string, as werkzeug's LocalProxy does: it passes isinstance(proxy, str) without being one."""

    def __init__(self, value):
        self._value = value

    @property
    def __class__(self):
        return str

    def __len__(self):
        return len(self._value)

    def __iter__(self):
        return iter(self._value)

    def __getitem__(self, index):
        return self._value[index]


def test_str_proxy_is_serialized():
    assert isinstance(_StrProxy("ab"), str)
    assert ddwaf_object({"k": _StrProxy("ab")}).struct == {"k": ["a", "b"]}


@pytest.mark.parametrize(
    "obj, res",
    [
        ("a\x00b", "a\x00b"),  # embedded NUL, small (inline) string
        (b"x\x00y\x00z", "x\x00y\x00z"),  # embedded NULs in bytes
        ("\x00" * 14, "\x00" * 14),  # all NULs, exactly the 14-byte inline boundary
        ("", ""),  # empty small string
        ("a\x00" + "b" * 20, "a\x00" + "b" * 20),  # embedded NUL, heap (>14 bytes) string
    ],
)
def test_string_with_embedded_nul(obj, res):
    # libddwaf 2.0 strings are length-delimited (not NUL-terminated). Reading must preserve
    # embedded NUL bytes for both the inline "small string" and heap string representations.
    dd_obj = ddwaf_object(obj)
    assert dd_obj.struct == res


@pytest.mark.parametrize("container", ["list", "dict"])
def test_large_container_capped_at_uint16(container):
    # libddwaf 2.0 stores a container's size in a uint16. The builder must cap the number of
    # elements at DDWAF_OBJ_MAX_CAPACITY (65535) even on the create_without_limits path, and
    # record the truncation, rather than letting the native size field silently wrap.
    n = DDWAF_OBJ_MAX_CAPACITY + 2000
    if container == "list":
        value = list(range(n))
    else:
        value = {str(i): i for i in range(n)}
    obs = _observator()
    obj = ddwaf_object(
        value,
        observator=obs,
        max_objects=DDWAF_NO_LIMIT,
        max_depth=DDWAF_DEPTH_NO_LIMIT,
        max_string_length=DDWAF_NO_LIMIT,
    )
    result = obj.struct
    assert len(result) == DDWAF_OBJ_MAX_CAPACITY  # capped, not wrapped
    assert obs.container_size == n  # original size recorded as a truncation


def test_vendorized_xmltodict():
    # This test ensures that the vendored xmltodict generates the same structure as package xmltodict.
    import ddtrace.vendor.xmltodict as xmltodict

    test_file = """<?xml version="1.0" encoding="UTF-8"?>
<!-- Sample XML file for testing xmltodict -->
<root xmlns:ns="http://example.com/ns" xmlns="http://example.com/default">
    <!-- Attributes -->
    <elementWithAttributes id="123" type="example">
        Attribute testing
    </elementWithAttributes>

    <!-- Nested elements -->
    <nestedElements>
        <level1>
            <level2>
                <level3>Deeply nested content</level3>
            </level2>
        </level1>
    </nestedElements>

    <!-- Namespaces -->
    <ns:namespaceElement>
        <ns:child>Namespace content</ns:child>
    </ns:namespaceElement>

    <!-- CDATA -->
    <cdataExample><![CDATA[This is some <CDATA> content]]></cdataExample>

    <!-- Mixed content -->
    <mixedContent>
        Text before <child>child element</child> text after.
    </mixedContent>

    <!-- Empty element -->
    <emptyElement />

    <!-- List-like structure -->
    <items>
        <item>Item 1</item>
        <item>Item 2</item>
        <item>Item 3</item>
    </items>
</root>
"""
    parsed = xmltodict.parse(test_file)
    expected = {
        "root": {
            "@xmlns:ns": "http://example.com/ns",
            "@xmlns": "http://example.com/default",
            "elementWithAttributes": {"@id": "123", "@type": "example", "#text": "Attribute testing"},
            "nestedElements": {"level1": {"level2": {"level3": "Deeply nested content"}}},
            "ns:namespaceElement": {"ns:child": "Namespace content"},
            "cdataExample": "This is some <CDATA> content",
            "mixedContent": {"child": "child element", "#text": "Text before  text after."},
            "emptyElement": None,
            "items": {"item": ["Item 1", "Item 2", "Item 3"]},
        }
    }
    assert parsed == expected, f"Parsed XML does not match expected structure: {parsed} != {expected}"


if __name__ == "__main__":
    import atheris

    atheris.Setup(sys.argv, atheris.instrument_func(test_ddwaf_objects_wrapper.hypothesis.fuzz_one_input))
    atheris.Fuzz()
