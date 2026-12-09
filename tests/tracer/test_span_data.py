"""
Unit tests for the native SpanData class.

These tests focus on edge cases specific to the native/Rust implementation
that wouldn't be caught by testing the higher-level Span class.
"""

import pytest

from ddtrace._trace.sampling_rule import SamplingRule
from ddtrace._trace.span import Span
from ddtrace.constants import _SAMPLING_AGENT_DECISION
from ddtrace.constants import _SAMPLING_LIMIT_DECISION
from ddtrace.constants import _SAMPLING_RULE_DECISION
from ddtrace.constants import USER_KEEP
from ddtrace.constants import USER_REJECT
from ddtrace.internal.constants import SamplingMechanism
from ddtrace.internal.native._native import SpanData
from ddtrace.internal.sampling import SpanSamplingRule
from ddtrace.internal.sampling import _set_sampling_tags


def test_native_span_sampling():
    span = SpanData(name="native", trace_id=123, span_id=456)
    assert SamplingRule(sample_rate=1, name="native").matches(span)
    assert SamplingRule(sample_rate=1).sample(span)
    assert SpanSamplingRule(sample_rate=1, max_per_second=-1, name="native").sample(span)

    _set_sampling_tags(span, True, 1, SamplingMechanism.LOCAL_USER_TRACE_SAMPLING_RULE)
    context = span.context
    assert context.trace_id == 123
    assert context.span_id == 456
    assert context._is_remote is False
    assert context.sampling_priority == 2
    assert context._meta["_dd.p.dm"] == "-3"
    _set_sampling_tags(span, False, 0, SamplingMechanism.DEFAULT)
    assert span.context is context
    assert context._meta["_dd.p.dm"] == "-3"


@pytest.mark.parametrize("decision", [USER_KEEP, USER_REJECT, None])
@pytest.mark.parametrize("sampling_mechanism", [None, SamplingMechanism.MANUAL, SamplingMechanism.APPSEC])
def test_native_span_override_sampling_decision(decision, sampling_mechanism):
    root = SpanData(name="root")
    root.context._publish_sampling_decision(1, 0.5, True)
    child = SpanData(name="child", context=root.context)
    child._inherit_from_parent(root)
    sampling_keys = (_SAMPLING_RULE_DECISION, _SAMPLING_AGENT_DECISION, _SAMPLING_LIMIT_DECISION)
    for key in sampling_keys:
        root._set_attribute(key, 0.5)

    if sampling_mechanism is None:
        child._override_sampling_decision(decision)
    else:
        child._override_sampling_decision(decision, sampling_mechanism=sampling_mechanism)

    assert child.context.sampling_priority == decision
    assert root.context.sampling_priority == decision
    mechanism = SamplingMechanism.MANUAL if sampling_mechanism is None else sampling_mechanism
    assert root.context._meta["_dd.p.dm"] == f"-{mechanism}"
    assert root.context._otel_sampling_state_data == -1.0
    for key in sampling_keys:
        assert not root._has_attribute(key)


# =============================================================================
# Test Data Constants
# =============================================================================

# Values that are not valid string types - should trigger fallback behavior
INVALID_TYPE_VALUES = [
    pytest.param(42, id="integer"),
    pytest.param(3.14, id="float"),
    pytest.param(True, id="boolean"),
    pytest.param(["list"], id="list"),
    pytest.param({"key": "value"}, id="dict"),
    pytest.param((1, 2, 3), id="tuple"),
    pytest.param(object(), id="object"),
]

# Bytes that are not valid UTF-8 - should trigger fallback behavior
INVALID_UTF8_BYTES = [
    pytest.param(b"\xff\xfe", id="invalid_utf8_fffe"),
    pytest.param(b"\x80\x81", id="invalid_utf8_8081"),
    pytest.param(b"\xc0\xc1", id="invalid_utf8_c0c1"),
]

# Unicode strings that should be preserved exactly
UNICODE_STRINGS = [
    pytest.param("test-🔥-span", id="emoji"),
    pytest.param("日本語", id="japanese"),
    pytest.param("中文", id="chinese"),
    pytest.param("한글", id="korean"),
    pytest.param("العربية", id="arabic"),
    pytest.param("Ελληνικά", id="greek"),
    pytest.param("emoji-🚀-🎉-✨", id="multi_emoji"),
    pytest.param("mixed-日本語-🔥-test", id="mixed"),
]

# Valid UTF-8 bytes - should be preserved (zero-copy semantics)
UTF8_BYTES = [
    pytest.param(b"test-bytes", id="ascii_bytes"),
    pytest.param(b"hello-world", id="hello_bytes"),
    pytest.param("test-🔥".encode(), id="emoji_bytes"),
    pytest.param("日本語".encode(), id="japanese_bytes"),
]

# Strings with special characters that should be preserved
SPECIAL_CHARACTER_STRINGS = [
    pytest.param("test\nwith\nnewlines", id="newlines"),
    pytest.param("test\twith\ttabs", id="tabs"),
    pytest.param("test\x00null", id="null_byte"),
    pytest.param("test\rwith\rcarriage\rreturns", id="carriage_returns"),
    pytest.param("test\r\nwith\r\nwindows\r\nnewlines", id="windows_newlines"),
    pytest.param("test with    spaces", id="spaces"),
    pytest.param("test\u200bwith\u200bzero\u200bwidth", id="zero_width"),
]

# Property categories for parameterized tests
REQUIRED_STRING_PROPERTIES = ["name", "resource"]
OPTIONAL_STRING_PROPERTIES = ["service", "span_type"]
ALL_STRING_PROPERTIES = REQUIRED_STRING_PROPERTIES + OPTIONAL_STRING_PROPERTIES

# _span_api is special: constructor param is "span_api" but property getter/setter is "_span_api"
# Tests for _span_api are written explicitly rather than parameterized

# Values that are not valid numeric types - should trigger fallback behavior
INVALID_NUMERIC_VALUES = [
    pytest.param("string", id="string"),
    pytest.param(["list"], id="list"),
    pytest.param({"key": "value"}, id="dict"),
    pytest.param(object(), id="object"),
]


# =============================================================================
# Basic Creation Tests
# =============================================================================


def test_basic_creation():
    """SpanData can be created with just a name."""
    span = SpanData(name="test.span")
    assert span.name == "test.span"
    assert span.service is None
    # resource defaults to name when not provided
    assert span.resource == "test.span"
    assert span.span_type is None


def test_creation_accepts_extra_kwargs():
    """SpanData accepts extra kwargs without error (for subclass compatibility).

    Since SpanData.__new__ accepts *args/**kwargs, subclasses (like Span) can pass
    additional parameters without needing to override __new__. SpanData only uses
    'name', 'service', 'resource', 'span_type', and 'span_api'; other parameters are ignored but don't raise errors.
    """
    span = SpanData(
        name="test.span",
        service="test-service",
        resource="test-resource",
        span_type="web",
        trace_id=123,
        span_id=456,
        parent_id=789,
        start=1234567890.0,
        context=None,
        on_finish=None,
        span_api="custom-api",
        links=None,
    )
    assert span.name == "test.span"
    assert span.service == "test-service"
    assert span.resource == "test-resource"
    assert span.span_type == "web"
    assert span._span_api == "custom-api"


# =============================================================================
# Property Behavior Tests
# =============================================================================


def test_property_getters_setters():
    """Properties can be read and written."""
    span = SpanData(name="original", service="svc", resource="res")
    assert span.name == "original"
    assert span.service == "svc"
    assert span.resource == "res"

    span.name = "updated"
    span.service = "new-svc"
    span.resource = "new-res"
    assert span.name == "updated"
    assert span.service == "new-svc"
    assert span.resource == "new-res"


def test_service_none_handling():
    """service can be None and is distinct from empty string."""
    # Default to None
    span = SpanData(name="test")
    assert span.service is None

    # Explicit None
    span = SpanData(name="test", service=None)
    assert span.service is None

    # Can be set to None
    span.service = "service"
    assert span.service == "service"
    span.service = None
    assert span.service is None

    # Empty string is distinct from None
    span.service = ""
    assert span.service == ""
    assert span.service is not None


def test_resource_defaults_to_name():
    """resource defaults to name when not provided."""
    span = SpanData(name="test-name")
    assert span.resource == "test-name"

    # Resource and name should be the same object (zero-copy via clone_ref)
    # This verifies we're using PyBackedString.clone_ref instead of creating a new string
    assert span.name is span.resource

    # Explicitly provided resource overrides the default
    span = SpanData(name="test-name", resource="custom-resource")
    assert span.resource == "custom-resource"
    assert span.name == "test-name"
    # When explicitly provided, they should be different objects
    assert span.name is not span.resource


def test_property_independence():
    """Setting name to same value as service doesn't create shared reference."""
    span = SpanData(name="test-name")
    span.service = span.name

    assert span.service == "test-name"
    assert span.name == "test-name"
    assert span.resource == "test-name"  # resource defaults to name

    # Changing one shouldn't affect the others
    span.service = "different"
    assert span.service == "different"
    assert span.name == "test-name"
    assert span.resource == "test-name"

    # Changing resource doesn't affect name
    span.resource = "different-resource"
    assert span.resource == "different-resource"
    assert span.name == "test-name"


# =============================================================================
# Generic Invalid Type Tests
# =============================================================================


@pytest.mark.parametrize("prop", REQUIRED_STRING_PROPERTIES)
@pytest.mark.parametrize("invalid_value", INVALID_TYPE_VALUES)
def test_required_string_constructor_falls_back_to_empty_string(prop, invalid_value):
    """Required string properties fall back to empty string for invalid types in constructor."""
    props = {"name": "test"}
    props[prop] = invalid_value
    span = SpanData(**props)
    assert getattr(span, prop) == ""


@pytest.mark.parametrize("prop", REQUIRED_STRING_PROPERTIES)
@pytest.mark.parametrize("invalid_value", INVALID_TYPE_VALUES)
def test_required_string_setter_falls_back_to_empty_string(prop, invalid_value):
    """Required string property setters fall back to empty string for invalid types."""
    span = SpanData(name="test", resource="res")
    setattr(span, prop, invalid_value)
    assert getattr(span, prop) == ""


@pytest.mark.parametrize("prop", REQUIRED_STRING_PROPERTIES)
@pytest.mark.parametrize("invalid_bytes", INVALID_UTF8_BYTES)
def test_required_string_constructor_invalid_utf8_falls_back_to_empty_string(prop, invalid_bytes):
    """Required string properties fall back to empty string for invalid UTF-8 bytes."""
    props = {"name": "test"}
    props[prop] = invalid_bytes
    span = SpanData(**props)
    assert getattr(span, prop) == ""


@pytest.mark.parametrize("prop", REQUIRED_STRING_PROPERTIES)
@pytest.mark.parametrize("invalid_bytes", INVALID_UTF8_BYTES)
def test_required_string_setter_invalid_utf8_falls_back_to_empty_string(prop, invalid_bytes):
    """Required string property setters fall back to empty string for invalid UTF-8."""
    span = SpanData(name="test", resource="res")
    setattr(span, prop, invalid_bytes)
    assert getattr(span, prop) == ""


@pytest.mark.parametrize("prop", OPTIONAL_STRING_PROPERTIES)
@pytest.mark.parametrize("invalid_value", INVALID_TYPE_VALUES)
def test_optional_string_constructor_falls_back_to_none(prop, invalid_value):
    """Optional string properties fall back to None for invalid types in constructor."""
    span = SpanData(name="test", **{prop: invalid_value})
    assert getattr(span, prop) is None


@pytest.mark.parametrize("prop", OPTIONAL_STRING_PROPERTIES)
@pytest.mark.parametrize("invalid_value", INVALID_TYPE_VALUES)
def test_optional_string_setter_falls_back_to_none(prop, invalid_value):
    """Optional string property setters fall back to None for invalid types."""
    span = SpanData(name="test", **{prop: "valid"})
    setattr(span, prop, invalid_value)
    assert getattr(span, prop) is None


@pytest.mark.parametrize("prop", OPTIONAL_STRING_PROPERTIES)
@pytest.mark.parametrize("invalid_bytes", INVALID_UTF8_BYTES)
def test_optional_string_constructor_invalid_utf8_falls_back_to_none(prop, invalid_bytes):
    """Optional string properties fall back to None for invalid UTF-8 bytes."""
    span = SpanData(name="test", **{prop: invalid_bytes})
    assert getattr(span, prop) is None


@pytest.mark.parametrize("prop", OPTIONAL_STRING_PROPERTIES)
@pytest.mark.parametrize("invalid_bytes", INVALID_UTF8_BYTES)
def test_optional_string_setter_invalid_utf8_falls_back_to_none(prop, invalid_bytes):
    """Optional string property setters fall back to None for invalid UTF-8."""
    span = SpanData(name="test", **{prop: "valid"})
    setattr(span, prop, invalid_bytes)
    assert getattr(span, prop) is None


# =============================================================================
# Generic Valid String Tests
# =============================================================================


@pytest.mark.parametrize("prop", ALL_STRING_PROPERTIES)
@pytest.mark.parametrize("unicode_string", UNICODE_STRINGS)
def test_unicode_string_constructor_preserves_value(prop, unicode_string):
    """Unicode strings are preserved correctly in constructor."""
    props = {"name": "test"}
    props[prop] = unicode_string
    span = SpanData(**props)
    assert getattr(span, prop) == unicode_string


@pytest.mark.parametrize("prop", ALL_STRING_PROPERTIES)
@pytest.mark.parametrize("unicode_string", UNICODE_STRINGS)
def test_unicode_string_setter_preserves_value(prop, unicode_string):
    """Unicode strings are preserved correctly via setters."""
    span = SpanData(name="test", service="svc", resource="res")
    setattr(span, prop, unicode_string)
    assert getattr(span, prop) == unicode_string


@pytest.mark.parametrize("prop", ALL_STRING_PROPERTIES)
@pytest.mark.parametrize("bytes_value", UTF8_BYTES)
def test_utf8_bytes_constructor_preserves_value(prop, bytes_value):
    """Valid UTF-8 bytes values are preserved in constructor."""
    props = {"name": "test"}
    props[prop] = bytes_value
    span = SpanData(**props)
    assert getattr(span, prop) == bytes_value


@pytest.mark.parametrize("prop", ALL_STRING_PROPERTIES)
@pytest.mark.parametrize("bytes_value", UTF8_BYTES)
def test_utf8_bytes_setter_preserves_value(prop, bytes_value):
    """Valid UTF-8 bytes values are preserved via setters."""
    span = SpanData(name="test", service="svc", resource="res")
    setattr(span, prop, bytes_value)
    assert getattr(span, prop) == bytes_value


@pytest.mark.parametrize("prop", ALL_STRING_PROPERTIES)
@pytest.mark.parametrize("special_string", SPECIAL_CHARACTER_STRINGS)
def test_special_characters_constructor_preserves_value(prop, special_string):
    """Special characters (newlines, tabs, null bytes, etc.) are preserved in constructor."""
    props = {"name": "test"}
    props[prop] = special_string
    span = SpanData(**props)
    assert getattr(span, prop) == special_string


@pytest.mark.parametrize("prop", ALL_STRING_PROPERTIES)
@pytest.mark.parametrize("special_string", SPECIAL_CHARACTER_STRINGS)
def test_special_characters_setter_preserves_value(prop, special_string):
    """Special characters are preserved via setters."""
    span = SpanData(name="test", service="svc", resource="res")
    setattr(span, prop, special_string)
    assert getattr(span, prop) == special_string


@pytest.mark.parametrize("prop", ALL_STRING_PROPERTIES)
@pytest.mark.parametrize("length", [100, 1000, 10000, 100000])
def test_long_strings_constructor_handled(prop, length):
    """Very long strings are handled correctly in constructor."""
    long_string = "x" * length
    props = {"name": "test"}
    props[prop] = long_string
    span = SpanData(**props)
    assert getattr(span, prop) == long_string
    assert len(getattr(span, prop)) == length


@pytest.mark.parametrize("prop", ALL_STRING_PROPERTIES)
@pytest.mark.parametrize("length", [100, 1000, 10000, 100000])
def test_long_strings_setter_handled(prop, length):
    """Very long strings are handled correctly via setters."""
    long_string = "x" * length
    span = SpanData(name="test", service="svc", resource="res")
    setattr(span, prop, long_string)
    assert getattr(span, prop) == long_string
    assert len(getattr(span, prop)) == length


# =============================================================================
# Interning Tests
# =============================================================================


def test_string_interning():
    """Verify that PyBackedString uses Python string interning for static strings."""
    # When we set a property, then read it back, we should get the same object
    # (for interned strings) or at least the same value
    span = SpanData(name="test")

    # Get the name twice - should be the same object if interned
    name1 = span.name
    name2 = span.name

    # At minimum they should be equal
    assert name1 == name2

    # For small identifier-like strings, Python typically interns them
    # so they should be the same object
    assert name1 is name2

    # Setting different fields to the same string value should also use the same interned string
    span.service = "test"
    assert span.name is span.service


def test_rust_static_string_interning():
    """Verify that Rust-created static strings (e.g., defaults) use PyString::intern.

    When PyBackedString has no Python object (tag == Static), as_py() calls
    PyString::intern(py, self.deref()) to create an interned Python string.
    This happens for default/fallback values created by Rust code.
    """
    # Create two spans with invalid name values that fall back to default (empty string)
    # The fallback uses PyBackedString::default() which is a Static-tagged value (no py_object)
    span1 = SpanData(name=42)  # Invalid, falls back to ""
    span2 = SpanData(name=["invalid"])  # Invalid, falls back to ""

    # Both should return the same interned empty string object
    name1 = span1.name
    name2 = span2.name

    assert name1 == ""
    assert name2 == ""
    # The key test: both should be the same interned object since they're both
    # Rust static strings returned via PyString::intern
    assert name1 is name2

    # Similarly for multiple reads from the same span
    name3 = span1.name
    assert name1 is name3


# =============================================================================
# Subclassing Tests
# =============================================================================


def test_subclass_override_new():
    """Subclass can override __new__ and call super().__new__()."""

    class CustomSpanData(SpanData):
        def __new__(cls, name, service=None, custom_field=None):
            return super().__new__(cls, name=name, service=service)

    span = CustomSpanData(name="test", service="my-service", custom_field="custom")
    assert span.name == "test"
    assert span.service == "my-service"


def test_subclass_add_slots():
    """Subclass can add __slots__ for additional attributes."""

    class CustomSpanData(SpanData):
        __slots__ = ["custom_attribute"]

    span = CustomSpanData(name="test", service="my-service")
    span.custom_attribute = "custom-value"

    assert span.name == "test"
    assert span.service == "my-service"
    assert span.custom_attribute == "custom-value"


def test_subclass_inherits_properties():
    """Subclass inherits name/service properties correctly."""

    class CustomSpanData(SpanData):
        pass

    span = CustomSpanData(name="test", service="my-service")
    assert span.name == "test"
    assert span.service == "my-service"

    span.name = "updated"
    span.service = "updated-service"
    assert span.name == "updated"
    assert span.service == "updated-service"


# =============================================================================
# Edge Case Tests
# =============================================================================


def test_empty_string_name():
    """Empty string is a valid name."""
    span = SpanData(name="")
    assert span.name == ""


def test_service_none_to_string_transitions():
    """Service can transition between None and string values."""
    span = SpanData(name="test")
    assert span.service is None

    span.service = "service-1"
    assert span.service == "service-1"

    span.service = None
    assert span.service is None

    span.service = "service-2"
    assert span.service == "service-2"


# =============================================================================
# Numeric Property Tests
# =============================================================================


def test_start_ns_getter_setter():
    """start_ns can be read and written."""
    import time

    # start_ns is now set to current time by default (via wall_clock_ns in Rust)
    before = time.time_ns()
    span = SpanData(name="test")
    after = time.time_ns()
    assert before <= span.start_ns <= after

    span.start_ns = 1234567890
    assert span.start_ns == 1234567890

    span.start_ns = 9999999999
    assert span.start_ns == 9999999999


def test_start_ns_accepts_float():
    """start_ns accepts float values (truncated to int)."""
    span = SpanData(name="test")
    span.start_ns = 1234567890.5
    assert span.start_ns == 1234567890

    span.start_ns = 9999999999.9
    assert span.start_ns == 9999999999


@pytest.mark.parametrize("invalid_value", INVALID_NUMERIC_VALUES)
def test_start_ns_invalid_types_fall_back_to_zero(invalid_value):
    """start_ns falls back to 0 for invalid types."""
    span = SpanData(name="test")
    span.start_ns = 100
    assert span.start_ns == 100

    span.start_ns = invalid_value
    assert span.start_ns == 0


def test_duration_ns_getter_setter():
    """duration_ns can be read and written."""
    span = SpanData(name="test")
    assert span.duration_ns is None  # default (sentinel)

    span.duration_ns = 5000000
    assert span.duration_ns == 5000000

    span.duration_ns = 1000000000
    assert span.duration_ns == 1000000000


def test_duration_ns_none_handling():
    """duration_ns can be set to None (stores as 0 sentinel)."""
    span = SpanData(name="test")
    assert span.duration_ns is None

    span.duration_ns = 5000000
    assert span.duration_ns == 5000000

    span.duration_ns = None
    assert span.duration_ns is None


def test_duration_ns_accepts_float():
    """duration_ns accepts float values (truncated to int)."""
    span = SpanData(name="test")
    span.duration_ns = 1234567890.5
    assert span.duration_ns == 1234567890

    span.duration_ns = 9999999999.9
    assert span.duration_ns == 9999999999


@pytest.mark.parametrize("invalid_value", INVALID_NUMERIC_VALUES)
def test_duration_ns_invalid_types_fall_back_to_none(invalid_value):
    """duration_ns falls back to None (0 sentinel) for invalid types."""
    span = SpanData(name="test")
    span.duration_ns = 100
    assert span.duration_ns == 100

    span.duration_ns = invalid_value
    assert span.duration_ns is None


def test_error_getter_setter():
    """error can be read and written."""
    span = SpanData(name="test")
    assert span.error == 0  # default

    span.error = 1
    assert span.error == 1

    span.error = 0
    assert span.error == 0


def test_error_bool_conversion():
    """error accepts bool values (converted to 0/1)."""
    span = SpanData(name="test")
    span.error = True
    assert span.error == 1

    span.error = False
    assert span.error == 0


@pytest.mark.parametrize("invalid_value", INVALID_NUMERIC_VALUES)
def test_error_invalid_types_fall_back_to_zero(invalid_value):
    """error falls back to 0 for invalid types."""
    span = SpanData(name="test")
    span.error = 1
    assert span.error == 1

    span.error = invalid_value
    assert span.error == 0


def test_finished_property():
    """finished property returns True when duration is set, False otherwise."""
    span = SpanData(name="test")
    assert span.finished is False  # duration is None (0 sentinel)

    span.duration_ns = 100
    assert span.finished is True

    span.duration_ns = 1000000000
    assert span.finished is True

    span.duration_ns = None
    assert span.finished is False


def test_finished_is_read_only():
    """finished property is read-only (no setter)."""
    span = SpanData(name="test")
    with pytest.raises(AttributeError):
        span.finished = True


# =============================================================================
# Start Parameter Handling Tests
# =============================================================================


def test_start_ns_default_captures_time():
    """start_ns is set to current time when start not provided."""
    import time

    before = time.time_ns()
    span = SpanData(name="test")
    after = time.time_ns()
    assert before <= span.start_ns <= after


def test_start_ns_from_seconds():
    """start parameter (in seconds) is converted to nanoseconds."""
    span = SpanData(name="test", start=1234567890.5)
    assert span.start_ns == 1234567890500000000


def test_start_ns_from_int_seconds():
    """start parameter accepts integer seconds."""
    span = SpanData(name="test", start=1234567890)
    assert span.start_ns == 1234567890000000000


def test_start_ns_invalid_value_falls_back_to_current_time():
    """start parameter with invalid value falls back to current time."""
    import time

    before = time.time_ns()
    span = SpanData(name="test", start="invalid")
    after = time.time_ns()
    assert before <= span.start_ns <= after


# =============================================================================
# Parent ID Property Tests
# =============================================================================


def test_parent_id_default_is_none():
    """parent_id defaults to None (0 in Rust → None in Python)."""
    span = SpanData(name="test")
    assert span.parent_id is None


def test_parent_id_constructor_with_value():
    """parent_id can be set via constructor."""
    span = SpanData(name="test", parent_id=123)
    assert span.parent_id == 123

    span = SpanData(name="test", parent_id=9999999999)
    assert span.parent_id == 9999999999


def test_parent_id_constructor_with_none():
    """parent_id can be explicitly set to None via constructor."""
    span = SpanData(name="test", parent_id=None)
    assert span.parent_id is None


def test_parent_id_setter_with_int():
    """parent_id setter accepts int values."""
    span = SpanData(name="test")
    assert span.parent_id is None

    span.parent_id = 456
    assert span.parent_id == 456

    span.parent_id = 7777777777
    assert span.parent_id == 7777777777


def test_parent_id_setter_with_none():
    """parent_id setter accepts None and returns None."""
    span = SpanData(name="test", parent_id=123)
    assert span.parent_id == 123

    span.parent_id = None
    assert span.parent_id is None


def test_parent_id_setter_with_zero():
    """parent_id setter with 0 returns None (0 means no parent)."""
    span = SpanData(name="test", parent_id=123)
    assert span.parent_id == 123

    span.parent_id = 0
    assert span.parent_id is None


def test_parent_id_constructor_with_zero():
    """parent_id constructor with 0 returns None."""
    span = SpanData(name="test", parent_id=0)
    assert span.parent_id is None


@pytest.mark.parametrize("invalid_value", INVALID_NUMERIC_VALUES)
def test_parent_id_setter_invalid_types_keep_current_value(invalid_value):
    """parent_id setter with invalid types keeps current value."""
    span = SpanData(name="test", parent_id=123)
    assert span.parent_id == 123

    span.parent_id = invalid_value
    assert span.parent_id == 123  # Should keep the original value


def test_parent_id_setter_invalid_types_on_none():
    """parent_id setter with invalid types keeps None if that was the current value."""
    span = SpanData(name="test")
    assert span.parent_id is None

    span.parent_id = "invalid"
    assert span.parent_id is None  # Should keep None


def test_parent_id_constructor_invalid_types_default_to_none():
    """parent_id constructor with invalid types defaults to None (0)."""
    span = SpanData(name="test", parent_id="invalid")
    assert span.parent_id is None

    span = SpanData(name="test", parent_id=["list"])
    assert span.parent_id is None


# =============================================================================
# span_id Tests
# =============================================================================


def test_span_id_basic():
    """span_id can be get and set."""
    span = SpanData(name="test")
    # Default: random u64
    assert isinstance(span.span_id, int)
    assert span.span_id > 0

    # Can set to specific value
    span.span_id = 12345
    assert span.span_id == 12345


def test_span_id_default_random():
    """span_id defaults to random u64 when not provided."""
    span = SpanData(name="test")
    assert isinstance(span.span_id, int)
    assert span.span_id > 0

    # Each span should get a different random ID
    span2 = SpanData(name="test2")
    assert span.span_id != span2.span_id


def test_span_id_none_generates_random():
    """span_id=None generates a random ID."""
    span = SpanData(name="test", span_id=None)
    assert isinstance(span.span_id, int)
    assert span.span_id > 0


def test_span_id_invalid_type_in_constructor():
    """Invalid span_id type in constructor generates random ID instead of raising."""
    span = SpanData(name="test", span_id="invalid")
    assert isinstance(span.span_id, int)
    assert span.span_id > 0


def test_span_id_setter_invalid_type():
    """Setting span_id to invalid type is silently ignored."""
    span = SpanData(name="test", span_id=12345)
    original_id = span.span_id
    assert original_id == 12345

    # Invalid type: should be ignored
    span.span_id = "invalid"
    assert span.span_id == original_id  # Unchanged


def test_span_id_zero():
    """span_id can be set to zero."""
    span = SpanData(name="test", span_id=0)
    assert span.span_id == 0


def test_span_id_max_u64():
    """span_id can be set to max u64 value."""
    max_u64 = (2**64) - 1
    span = SpanData(name="test", span_id=max_u64)
    assert span.span_id == max_u64


def test_span_id_overflow():
    """span_id values larger than u64 are truncated to 64 bits."""
    # Python int larger than u64
    large_value = (2**64) + 123
    span = SpanData(name="test", span_id=large_value)
    # Should truncate to 64 bits (take lower 64 bits)
    # This behavior depends on how PyO3 handles overflow - may wrap or raise
    # For now, just verify it doesn't crash
    assert isinstance(span.span_id, int)
    assert span.span_id != large_value
    assert 0 < span.span_id <= (2**64) - 1


def test_span_id_larger_than_u64_setter():
    """Setting span_id to value larger than u64 max is silently ignored."""
    # This could happen if someone accidentally tries to set span_id = trace_id
    span = SpanData(name="test", span_id=12345)
    original_id = span.span_id
    assert original_id == 12345

    # Try to set to a value larger than u64 max
    larger_than_u64 = (2**64) + 67890
    span.span_id = larger_than_u64

    # Should be silently ignored, keeping the original value
    assert span.span_id == original_id
    assert span.span_id == 12345


# =============================================================================
# trace_id Tests
# =============================================================================


def test_trace_id_auto_generation():
    """trace_id defaults to random 128-bit value when not provided."""
    span = SpanData(name="test")
    assert isinstance(span.trace_id, int)
    assert span.trace_id > 0

    # Verify randomness - creating multiple spans should give different IDs
    span2 = SpanData(name="test")
    assert span.trace_id != span2.trace_id


def test_trace_id_explicit_value():
    """trace_id can be explicitly provided and roundtrips correctly."""
    span = SpanData(name="test", trace_id=12345)
    assert span.trace_id == 12345


def test_trace_id_invalid_type_generates_random():
    """trace_id with invalid type generates random ID instead of raising."""
    span = SpanData(name="test", trace_id="foo")
    assert isinstance(span.trace_id, int)
    assert span.trace_id != 0

    span2 = SpanData(name="test", trace_id=[123])
    assert isinstance(span2.trace_id, int)
    assert span2.trace_id != 0


def test_trace_id_128bit_roundtrip():
    """128-bit trace_id values are stored and retrieved as-is."""
    max_u64 = (2**64) - 1
    trace_id_128 = max_u64 + 12345  # Value larger than 64 bits

    span = SpanData(name="test", trace_id=trace_id_128)

    assert span.trace_id == trace_id_128
    assert span.trace_id > max_u64


def test_trace_id_64bit_roundtrip():
    """64-bit trace_id values are stored and retrieved as-is (no masking)."""
    trace_id_64 = 0x1234567890ABCDEF

    span = SpanData(name="test", trace_id=trace_id_64)

    assert span.trace_id == trace_id_64


def test_trace_id_max_u128():
    """trace_id can handle max u128 value."""
    max_u128 = (2**128) - 1
    span = SpanData(name="test", trace_id=max_u128)

    assert span.trace_id == max_u128


def test_trace_id_setter_invalid_ignored():
    """Setting trace_id with invalid type is silently ignored."""
    span = SpanData(name="test", trace_id=123)
    original_id = span.trace_id
    assert original_id == 123

    # Invalid type should be silently ignored (no change)
    span.trace_id = "invalid"
    assert span.trace_id == original_id

    # Valid type should work
    span.trace_id = 456
    assert span.trace_id == 456


def test_trace_id_setter_128bit_roundtrip():
    """Setting trace_id to a 128-bit value after construction is stored and returned as-is."""
    trace_id_128 = (0xDEADBEEF << 64) | 0x1234567890ABCDEF

    span = SpanData(name="test")
    span.trace_id = trace_id_128

    assert span.trace_id == trace_id_128


def test_trace_id_64bits_property():
    """_trace_id_64bits property always returns lower 64 bits."""
    trace_id_128 = (0xDEADBEEF << 64) | 0x1234567890ABCDEF

    span = SpanData(name="test", trace_id=trace_id_128)

    assert span._trace_id_64bits == 0x1234567890ABCDEF


@pytest.fixture()
def native_128bit_config():
    """Save and restore the native 128-bit trace ID config around a test."""
    from ddtrace.internal.native._native import config as native_config

    original = native_config.get_128_bit_trace_id_enabled()
    yield native_config
    native_config.set_128_bit_trace_id_enabled(original)


def test_trace_id_auto_generation_128bit_enabled(native_128bit_config):
    """With 128-bit mode enabled, auto-generated trace IDs exceed u64."""
    native_128bit_config.set_128_bit_trace_id_enabled(True)
    span = SpanData(name="test")
    assert span.trace_id > (2**64) - 1


def test_trace_id_auto_generation_64bit_disabled(native_128bit_config):
    """With 128-bit mode disabled, auto-generated trace IDs fit within u64."""
    native_128bit_config.set_128_bit_trace_id_enabled(False)
    span = SpanData(name="test")
    assert span.trace_id <= (2**64) - 1


def test_trace_id_explicit_64bit_preserved_in_128bit_mode(native_128bit_config):
    """Explicit 64-bit trace IDs are stored as-is even when 128-bit mode is enabled."""
    native_128bit_config.set_128_bit_trace_id_enabled(True)
    trace_id_64 = 0x1234567890ABCDEF
    span = SpanData(name="test", trace_id=trace_id_64)
    assert span.trace_id == trace_id_64


def test_trace_id_explicit_128bit_preserved_in_64bit_mode(native_128bit_config):
    """Explicit 128-bit trace IDs are stored as-is even when 128-bit mode is disabled."""
    native_128bit_config.set_128_bit_trace_id_enabled(False)
    trace_id_128 = (0xDEADBEEF << 64) | 0x1234567890ABCDEF
    span = SpanData(name="test", trace_id=trace_id_128)
    assert span.trace_id == trace_id_128


# =============================================================================
# _span_api Property Tests
# =============================================================================


def test_span_api_default():
    """_span_api defaults to "datadog" when not provided."""
    span = SpanData(name="test")
    assert span._span_api == "datadog"


def test_span_api_constructor():
    """_span_api can be set via constructor."""
    span = SpanData(name="test", span_api="opentelemetry")
    assert span._span_api == "opentelemetry"


def test_span_api_getter_setter():
    """_span_api can be read and written."""
    span = SpanData(name="test")
    assert span._span_api == "datadog"

    span._span_api = "custom-api"
    assert span._span_api == "custom-api"


@pytest.mark.parametrize("invalid_value", INVALID_TYPE_VALUES)
def test_span_api_invalid_types_fall_back_to_empty_string(invalid_value):
    """_span_api falls back to empty string for invalid types."""
    # Constructor
    span = SpanData(name="test", span_api=invalid_value)
    assert span._span_api == ""

    # Setter
    span = SpanData(name="test")
    span._span_api = invalid_value
    assert span._span_api == ""


@pytest.mark.parametrize("invalid_bytes", INVALID_UTF8_BYTES)
def test_span_api_invalid_utf8_falls_back_to_empty_string(invalid_bytes):
    """_span_api falls back to empty string for invalid UTF-8 bytes."""
    # Constructor
    span = SpanData(name="test", span_api=invalid_bytes)
    assert span._span_api == ""

    # Setter
    span = SpanData(name="test")
    span._span_api = invalid_bytes
    assert span._span_api == ""


# =============================================================================
# Encoded meta_struct tests
# =============================================================================
#
# The live struct-tag dicts belong to Span (see test_span.py). The native span
# only holds their msgpack encoding.


def test_meta_structs_start_empty_and_round_trip():
    """The native span stores the encoded form only, and keeps one entry per key."""
    span = SpanData(name="test")
    assert not span._has_meta_structs()
    assert span._get_meta_structs() == {}
    assert span._get_meta_struct("k") is None
    span._set_meta_struct("k", b"\x81\xa1v\x01")
    span._set_meta_struct("k", b"\x81\xa1v\x02")
    span._set_meta_struct("j", b"\xc0")
    assert span._has_meta_structs()
    assert span._get_meta_struct("k") == b"\x81\xa1v\x02"
    assert span._get_meta_structs() == {"k": b"\x81\xa1v\x02", "j": b"\xc0"}


def test_remove_meta_struct_returns_the_value_and_keeps_the_order():
    """A product that drops its tag after finish, as LLMObs does, removes only that key."""
    span = SpanData(name="test")
    span._set_meta_struct("a", b"\x01")
    span._set_meta_struct("b", b"\x02")
    span._set_meta_struct("c", b"\x03")
    assert span._remove_meta_struct("b") == b"\x02"
    assert span._remove_meta_struct("b") is None
    assert span._remove_meta_struct("missing") is None
    assert list(span._get_meta_structs().items()) == [("a", b"\x01"), ("c", b"\x03")]
    assert span._remove_meta_struct("a") == b"\x01"
    assert span._remove_meta_struct("c") == b"\x03"
    assert not span._has_meta_structs()


def test_encode_struct_tags_on_a_native_span_is_a_no_op():
    """The writer encodes every span it takes; a native span has no live struct tags to encode."""
    span = SpanData(name="test")
    span._set_meta_struct("k", b"\x01")
    assert span._encode_struct_tags() is None
    assert span._get_meta_structs() == {"k": b"\x01"}


@pytest.mark.parametrize(
    "key,value",
    [
        ("k", {"v": 1}),
        ("k", "text"),
        ("k", bytearray(b"\x01")),
        ("k", None),
        (1, b"\x01"),
        (None, b"\x01"),
    ],
)
def test_set_meta_struct_rejects_non_bytes(key, value):
    """Native storage holds `str -> bytes`, so anything else is a programming error."""
    span = SpanData(name="test")
    with pytest.raises(TypeError):
        span._set_meta_struct(key, value)
    assert not span._has_meta_structs()


# =============================================================================
# ctx-item store API tests
# =============================================================================


@pytest.mark.parametrize("factory", [lambda: SpanData(name="test"), lambda: _make_span("test")])
def test_ctx_item_basic_operations(factory):
    from types import MappingProxyType

    span = factory()
    assert span._get_ctx_item("missing") is None
    # Empty _set_ctx_items on a fresh span is a no-op.
    span._set_ctx_items({})
    assert span._get_ctx_item("missing") is None

    span._set_ctx_item("k1", {"nested": [1, 2]})
    assert span._get_ctx_item("k1") == {"nested": [1, 2]}
    assert span._get_ctx_item("missing") is None

    # Overwriting with None returns None without raising.
    span._set_ctx_item("k1", None)
    assert span._get_ctx_item("k1") is None

    span._set_ctx_items({"a": 1, "b": "two"})
    span._set_ctx_items(MappingProxyType({"c": 3}))
    assert span._get_ctx_item("a") == 1
    assert span._get_ctx_item("b") == "two"
    assert span._get_ctx_item("c") == 3

    # Ctx items are in-memory only and do not appear in attributes or meta_struct.
    assert span._get_attributes() == {}
    assert not span._has_meta_structs()

    # Non-empty _set_ctx_items lazily initializes ctx_store on a fresh span.
    fresh = factory()
    fresh._set_ctx_items({"x": 10, "y": 20})
    assert fresh._get_ctx_item("x") == 10
    assert fresh._get_ctx_item("y") == 20


def _make_span(name: str):
    from ddtrace._trace.span import Span

    return Span(name)


def test_ctx_item_reentrant_access_does_not_fail_borrow():
    """Replacing a ctx item or hashing a key that mutates the span must not raise Already borrowed."""
    span = SpanData(name="reentrant")
    observed = []

    class ReentrantValue:
        def __init__(self, marker: str):
            self.marker = marker

        def __del__(self):
            observed.append(span._get_ctx_item("other"))
            span._set_ctx_item(self.marker, True)

    class ReentrantKey(str):
        def __hash__(self):
            observed.append(span._get_ctx_item("other"))
            span._set_ctx_item("from_hash", True)
            return super().__hash__()

    span._set_ctx_item("other", "ok")
    span._set_ctx_item("k", ReentrantValue("from_del"))
    span._set_ctx_item("k", ReentrantValue("from_del_items"))
    assert span._get_ctx_item("from_del") is True

    span._set_ctx_items({"k": "replacement"})
    assert span._get_ctx_item("from_del_items") is True

    rk = ReentrantKey("k")
    assert span._get_ctx_item(rk) == "replacement"
    assert span._get_ctx_item("from_hash") is True
    assert "ok" in observed


def test_ctx_item_first_write_gc_callback_reentrancy():
    """A GC callback firing during lazy ctx_store allocation must not hit a held SpanData borrow."""
    import gc

    spans = [SpanData(name=f"gc-reentrant-{i}") for i in range(128)]
    active_span = None
    gc_fired = False
    errors: list[BaseException] = []

    def on_gc(phase, _info):
        nonlocal gc_fired
        if phase == "start" and active_span is not None:
            gc_fired = True
            try:
                active_span._get_ctx_item("k")
                active_span._set_ctx_item("from_gc", True)
            except BaseException as exc:
                errors.append(exc)

    old_threshold = gc.get_threshold()
    gc_was_enabled = gc.isenabled()
    # Drain CPython's dict freelist right before the loop so PyDict_New inside _set_ctx_item
    # allocates via _PyObject_GC_New and triggers cyclic GC synchronously.
    _freelist_drain = [{} for _ in range(128)]
    gc.callbacks.append(on_gc)
    try:
        gc.enable()
        gc.set_threshold(1, 1, 1)
        for i in range(len(spans)):
            span = spans[i]
            active_span = span
            try:
                span._set_ctx_item("k", i)
            finally:
                active_span = None
            assert span._get_ctx_item("k") == i
    finally:
        gc.callbacks.remove(on_gc)
        gc.set_threshold(*old_threshold)
        if not gc_was_enabled:
            gc.disable()
        del _freelist_drain

    assert not errors, errors
    assert gc_fired
    assert any(s._get_ctx_item("from_gc") is True for s in spans)


# =============================================================================
# Cyclic GC support
# =============================================================================
#
# Regression tests for the memory leak fixed in dd-trace-py v4.x: native
# pyclasses (SpanData, SpanLink, SpanEvent) used to hold `Py<PyDict>` /
# `Py<PyAny>` slots without implementing `__traverse__` / `__clear__`, so any
# reference cycle that passed through `meta_struct`, span-link attributes, or
# span-event attributes was invisible to CPython's cyclic GC and leaked.
#
# These tests build the canonical cycle (span -> dict -> list -> span) and
# assert that `gc.collect()` reclaims the spans. Without the GC traversal
# support these tests fail by leaving live objects in `gc.get_objects()`.


def _count_objects_of_type(typename):
    import gc

    return sum(1 for o in gc.get_objects() if type(o).__name__ == typename)


def test_span_data_is_gc_tracked():
    """Without `__traverse__`/`__clear__`, PyO3 leaves the class as a
    non-GC-tracked type, hiding any cycles passing through its `Py<...>`
    fields. This regressed in 4.x and is the root cause of the leak.
    """
    import gc

    assert gc.is_tracked(SpanData(name="probe"))


def test_span_link_is_gc_tracked():
    import gc

    from ddtrace.internal.native._native import SpanLink

    assert gc.is_tracked(SpanLink(trace_id=1, span_id=1))


def test_span_event_is_gc_tracked():
    import gc

    from ddtrace.internal.native._native import SpanEvent

    assert gc.is_tracked(SpanEvent(name="evt"))


def test_span_link_attributes_cycle_is_collectable():
    """Cycles formed via SpanLink.attributes must be reclaimable.

    Pre-fix: `SpanLink` held `attributes: Py<PyDict>` without GC traversal.
    """
    import gc

    from ddtrace.internal.native._native import SpanLink

    initial = _count_objects_of_type("SpanLink")
    gc_was_enabled = gc.isenabled()
    gc.disable()
    try:
        N = 200
        for i in range(N):
            link = SpanLink(trace_id=i + 1, span_id=i + 1)
            cycle_list = []
            link.attributes["self_ref"] = cycle_list
            cycle_list.append(link)
            del link
            del cycle_list
        assert _count_objects_of_type("SpanLink") - initial == N
        freed = gc.collect()
        assert freed > 0, "gc.collect freed nothing — SpanLink is not GC-tracked"
        assert _count_objects_of_type("SpanLink") == initial
    finally:
        if gc_was_enabled:
            gc.enable()


def test_span_event_attributes_cycle_is_collectable():
    """Cycles formed via SpanEvent.attributes must be reclaimable.

    Pre-fix: `SpanEvent` held `attributes: Py<PyDict>` without GC traversal.
    """
    import gc

    from ddtrace.internal.native._native import SpanEvent

    initial = _count_objects_of_type("SpanEvent")
    gc_was_enabled = gc.isenabled()
    gc.disable()
    try:
        N = 200
        for _ in range(N):
            event = SpanEvent(name="cycle.via.event_attrs")
            cycle_list = []
            event.attributes["self_ref"] = cycle_list
            cycle_list.append(event)
            del event
            del cycle_list
        assert _count_objects_of_type("SpanEvent") - initial == N
        freed = gc.collect()
        assert freed > 0, "gc.collect freed nothing — SpanEvent is not GC-tracked"
        assert _count_objects_of_type("SpanEvent") == initial
    finally:
        if gc_was_enabled:
            gc.enable()


def test_full_span_meta_struct_cycle_is_collectable():
    """End-to-end test using the real Span class (which subclasses SpanData)
    with the tracer flow. Mirrors the regression seen in production where a
    cycle formed via meta_struct caused live-heap accumulation proportional
    to traced call volume.

    Uses weakrefs to the specific spans we create instead of a global object
    count so the assertion is immune to incidental Span instances created by
    background tracer/telemetry threads in the same process.
    """
    import gc
    import weakref

    refs: list[weakref.ReferenceType] = []
    gc_was_enabled = gc.isenabled()
    gc.disable()
    try:
        N = 200
        for _ in range(N):
            span = Span(name="cycle.full.span")
            cycle_list = []
            span._set_struct_tag("self_ref", {"holder": cycle_list})
            cycle_list.append(span)
            span.finish()
            refs.append(weakref.ref(span))
            del span
            del cycle_list
        # All N spans are kept alive by the cycle (gc disabled, refcount alone
        # cannot break the cycle).
        alive = sum(1 for r in refs if r() is not None)
        assert alive == N, f"expected {N} live spans before gc, got {alive}"
        gc.collect()
        gc.collect()
        # All N must be reclaimed after a cyclic-GC pass.
        alive = sum(1 for r in refs if r() is not None)
        assert alive == 0, f"{alive}/{N} cyclic spans uncollectable after gc.collect"
    finally:
        if gc_was_enabled:
            gc.enable()


def test_span_event_string_attribute_value_cycle_is_collectable():
    """Cycle through a span-event *attribute value*, not just the attribute key.

    `_add_event` stores string attribute values as ``PyBackedString`` inside
    ``AttributeAnyValue::SingleValue(String(...))`` (or inside an ``Array(...)``).
    The ``PyBackedString`` keeps the original Python object alive (via its
    `py_object` field), so a ``str`` subclass with a ``__dict__`` back-reference
    to the span closes a
    cycle that GC traversal must follow through the value side too. Without
    visiting attribute values the cycle survives ``gc.collect()`` even after
    `__traverse__` was added on the key/key-only path.
    """
    import gc

    from ddtrace.internal.native._native import SpanData

    class CycleStr(str):
        pass

    initial = _count_objects_of_type("SpanData")
    gc_was_enabled = gc.isenabled()
    gc.disable()
    try:
        N = 200
        for _ in range(N):
            span = SpanData(name="cycle.via.event_value")
            value = CycleStr("v")
            value.span = span
            span._add_event("evt", attributes={"k": value})
            del span
            del value
        assert _count_objects_of_type("SpanData") - initial == N
        freed = gc.collect()
        assert freed > 0, "gc.collect freed nothing — span event attribute values are not visited"
        assert _count_objects_of_type("SpanData") == initial
    finally:
        if gc_was_enabled:
            gc.enable()


def test_span_event_string_attribute_value_in_array_cycle_is_collectable():
    """Same as the previous test but the cyclic string sits inside an
    ``AttributeAnyValue::Array``. Verifies the array branch of the
    traversal.
    """
    import gc

    from ddtrace.internal.native._native import SpanData

    class CycleStr(str):
        pass

    initial = _count_objects_of_type("SpanData")
    gc_was_enabled = gc.isenabled()
    gc.disable()
    try:
        N = 200
        for _ in range(N):
            span = SpanData(name="cycle.via.event_value_array")
            value = CycleStr("v")
            value.span = span
            span._add_event("evt", attributes={"k": [value, value]})
            del span
            del value
        assert _count_objects_of_type("SpanData") - initial == N
        freed = gc.collect()
        assert freed > 0, "gc.collect freed nothing — array value branch not visited"
        assert _count_objects_of_type("SpanData") == initial
    finally:
        if gc_was_enabled:
            gc.enable()


def test_tracer_trace_meta_struct_cycle_is_collectable():
    """Production-shaped repro: drive the cycle through the public tracer API
    (``tracer.trace(...)``) rather than constructing Span instances directly.
    This is the exact pattern used by integrations writing per-request data
    into ``meta_struct`` (AppSec/IAST and similar) on a high-throughput
    service, which is what surfaced the regression in production.

    Uses weakrefs to the specific spans we create so the assertion is robust
    against background tracer activity that may incidentally create or
    finalize unrelated Span instances during the test.
    """
    import gc
    import weakref

    from ddtrace.trace import tracer

    refs: list[weakref.ReferenceType] = []
    gc_was_enabled = gc.isenabled()
    gc.disable()
    try:
        N = 200
        for _ in range(N):
            span = tracer.trace("cycle.via.tracer_trace")
            cycle_list = []
            span._set_struct_tag("self_ref", {"holder": cycle_list})
            cycle_list.append(span)
            span.finish()
            refs.append(weakref.ref(span))
            del span
            del cycle_list
        # The context provider's contextvar still holds the last finished
        # span; clear it so the only remaining strong references are the
        # cycles we deliberately built.
        tracer.context_provider.activate(None)
        alive = sum(1 for r in refs if r() is not None)
        assert alive == N, f"expected {N} live spans before gc, got {alive}"
        gc.collect()
        gc.collect()
        alive = sum(1 for r in refs if r() is not None)
        assert alive == 0, f"{alive}/{N} cyclic spans uncollectable after gc.collect"
    finally:
        if gc_was_enabled:
            gc.enable()


def test_ctx_store_cycle_is_collectable():
    """Cycles formed via _set_ctx_item must be reclaimed by gc.collect()."""
    import gc

    gc.collect()
    gc_was_enabled = gc.isenabled()
    gc.disable()
    try:
        before = _count_objects_of_type("SpanData")
        for _ in range(200):
            span = SpanData(name="cycle.via.ctx_store")
            cycle_list = []
            span._set_ctx_item("self_ref", cycle_list)
            cycle_list.append(span)
            del span
            del cycle_list
        assert _count_objects_of_type("SpanData") - before >= 200
        freed = gc.collect()
        assert freed > 0, "gc.collect freed nothing — SpanData ctx_store is not visited"
        assert _count_objects_of_type("SpanData") - before == 0
    finally:
        if gc_was_enabled:
            gc.enable()


def test_full_span_ctx_store_cycle_is_collectable():
    """Cycles formed via Span._set_ctx_item must be reclaimed by gc.collect()."""
    import gc
    import weakref

    from ddtrace._trace.span import Span

    refs: list[weakref.ReferenceType] = []
    gc_was_enabled = gc.isenabled()
    gc.disable()
    try:
        N = 200
        for _ in range(N):
            span = Span(name="cycle.full.span.ctx_store")
            cycle_list = []
            span._set_ctx_item("self_ref", cycle_list)
            cycle_list.append(span)
            refs.append(weakref.ref(span))
            del span
            del cycle_list
        alive = sum(1 for r in refs if r() is not None)
        assert alive == N, f"expected {N} live spans before gc, got {alive}"
        gc.collect()
        gc.collect()
        alive = sum(1 for r in refs if r() is not None)
        assert alive == 0, f"{alive}/{N} cyclic spans uncollectable after gc.collect"
    finally:
        if gc_was_enabled:
            gc.enable()
