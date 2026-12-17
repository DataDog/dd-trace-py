import html
import math
import re
import traceback
from typing import Any
from unittest import mock

from hypothesis import given
from hypothesis.strategies import text
import pytest

from ddtrace.appsec._iast._taint_tracking import OriginType
from ddtrace.appsec._iast._taint_tracking import as_formatted_evidence
from ddtrace.appsec._iast._taint_tracking import get_ranges
from ddtrace.appsec._iast._taint_tracking._taint_objects import taint_pyobject
from ddtrace.appsec._iast._taint_tracking._taint_objects import taint_pyobject_with_ranges
from ddtrace.appsec._iast._taint_tracking._taint_objects_base import get_tainted_ranges
from ddtrace.appsec._iast._taint_tracking.aspects import add_aspect
from ddtrace.internal.telemetry import telemetry_writer
from tests.appsec.iast.aspects.aspect_utils import BaseReplacement
from tests.appsec.iast.aspects.aspect_utils import _to_tainted_string_with_origin
from tests.appsec.iast.iast_utils import _iast_patched_module


mod = _iast_patched_module("benchmarks.bm.iast_fixtures.str_methods")


class TestOperatorModuloReplacement(BaseReplacement):
    def _assert_modulo_result(
        self,
        taint_escaped_template: str,
        taint_escaped_parameter: Any,
        expected_result: str,
        escaped_expected_result: str,
    ) -> None:
        template = _to_tainted_string_with_origin(taint_escaped_template)

        parameter: Any = tuple()
        if isinstance(taint_escaped_parameter, (tuple, list)):
            parameter = tuple([_to_tainted_string_with_origin(item) for item in taint_escaped_parameter])
        else:
            parameter = _to_tainted_string_with_origin(taint_escaped_parameter)

        result = mod.do_modulo(template, parameter)

        assert result == expected_result, f"Expected  {expected_result}. RESULT: {result}"
        assert as_formatted_evidence(result, tag_mapping_function=None) == escaped_expected_result

    def test_modulo_when_template_is_none_then_raises_attribute_error(self) -> None:
        with pytest.raises(TypeError, match=re.escape("unsupported operand type(s) for %: 'NoneType' and 'str'")):
            mod.do_modulo(None, "")

    def test_modulo_when_parameter_is_none_then_does_not_break(self) -> None:
        assert mod.do_modulo("%s", None) == "None"

    def test_modulo_between_ints(self) -> None:
        exists = False
        for counter in range(100):
            if mod.do_modulo(counter, 10) == 0:
                exists = True
        assert exists

    def test_modulo_when_positional_no_tainted_then_no_tainted_result(self) -> None:
        result = mod.do_modulo("template %s", "parameter")
        assert result, "template parameter"
        assert not get_ranges(result)

    def test_modulo_when_tainted_parameter_then_tainted_result(self) -> None:
        self._assert_modulo_result(
            taint_escaped_template="template %s",
            taint_escaped_parameter=":+-<input1>parameter<input1>-+:",
            expected_result="template parameter",
            escaped_expected_result="template :+-<input1>parameter<input1>-+:",
        )

    def test_modulo_when_tainted_template_range_no_percent_then_tainted_result(self) -> None:
        self._assert_modulo_result(
            taint_escaped_template=":+-<input1>template<input1>-+: %s",
            taint_escaped_parameter="parameter",
            expected_result="template parameter",
            escaped_expected_result=":+-<input1>template<input1>-+: parameter",
        )

    def test_modulo_when_tainted_template_range_with_percent_then_tainted_result(self) -> None:
        self._assert_modulo_result(
            taint_escaped_template="template :+-<input1>%s<input1>-+:",
            taint_escaped_parameter="parameter",
            expected_result="template parameter",
            escaped_expected_result="template :+-<input1>parameter<input1>-+:",
        )

    def test_modulo_when_multiple_tainted_parameter_then_tainted_result(self) -> None:
        self._assert_modulo_result(
            taint_escaped_template="template %s %s",
            taint_escaped_parameter=[":+-<input1>p1<input1>-+:", ":+-<input2>p2<input2>-+:"],
            expected_result="template p1 p2",
            escaped_expected_result="template :+-<input1>p1<input1>-+: :+-<input2>p2<input2>-+:",
        )

    def test_modulo_when_parameters_and_tainted_template_range_no_percent_then_tainted_result(self) -> None:
        self._assert_modulo_result(
            taint_escaped_template=":+-<input1>template<input1>-+: %s %s",
            taint_escaped_parameter=["p1", "p2"],
            expected_result="template p1 p2",
            escaped_expected_result=":+-<input1>template<input1>-+: p1 p2",
        )

    def test_modulo_when_parameters_and_tainted_template_range_with_percent_then_tainted_result(
        self,
    ) -> None:
        self._assert_modulo_result(
            taint_escaped_template="template :+-<input1>%s %s<input1>-+:",
            taint_escaped_parameter=["p1", "p2"],
            expected_result="template p1 p2",
            escaped_expected_result="template :+-<input1>p1 p2<input1>-+:",
        )

    def test_modulo_when_tainted_template_range_no_percent_and_tainted_param_then_tainted(self) -> None:
        self._assert_modulo_result(
            taint_escaped_template=":+-<input1>template<input1>-+: %s",
            taint_escaped_parameter=":+-<input2>parameter<input2>-+:",
            expected_result="template parameter",
            escaped_expected_result=":+-<input1>template<input1>-+: :+-<input2>parameter<input2>-+:",
        )

    def test_modulo_when_tainted_template_range_with_percent_and_tainted_param_then_tainted(self) -> None:
        self._assert_modulo_result(
            taint_escaped_template=":+-<input1>template %s<input1>-+:",
            taint_escaped_parameter=":+-<input1>parameter<input2>-+:",
            expected_result="template parameter",
            escaped_expected_result=":+-<input1>template <input1>-+::+-<input2>parameter<input2>-+:",
        )

    def test_modulo_when_ranges_overlap_then_give_preference_to_ranges_from_parameter(self) -> None:
        self._assert_modulo_result(
            taint_escaped_template=":+-<input1>template %s range overlapping<input1>-+:",
            taint_escaped_parameter=":+-<input2>parameter<input2>-+:",
            expected_result="template parameter range overlapping",
            escaped_expected_result=":+-<input1>template <input1>-+:"
            ":+-<input2>parameter<input2>-+:"
            ":+-<input1> range overlapping<input1>-+:",
        )

    def test_modulo_when_tainted_str_emoji_strings_then_tainted_result(self) -> None:
        self._assert_modulo_result(
            taint_escaped_template=":+-<input1>template⚠️<input1>-+: %s",
            taint_escaped_parameter=":+-<input2>parameter⚠️<input2>-+:",
            expected_result="template⚠️ parameter⚠️",
            escaped_expected_result=":+-<input1>template⚠️<input1>-+: :+-<input2>parameter⚠️<input2>-+:",
        )

    def test_modulo_when_tainted_unicode_emoji_strings_then_tainted_result(self) -> None:
        self._assert_modulo_result(
            taint_escaped_template=":+-<input1>template⚠️<input1>-+: %s",
            taint_escaped_parameter=":+-<input2>parameter⚠️<input2>-+:",
            expected_result="template⚠️ parameter⚠️",
            escaped_expected_result=":+-<input1>template⚠️<input1>-+: :+-<input2>parameter⚠️<input2>-+:",
        )

    def test_modulo_when_tainted_template_range_no_percent_and_param_not_str_then_tainted(self) -> None:
        self._assert_modulo_result(
            taint_escaped_template=":+-<input1>template<input1>-+: %0.2f",
            taint_escaped_parameter=math.pi,
            expected_result="template 3.14",
            escaped_expected_result=":+-<input1>template<input1>-+: 3.14",
        )

    def test_modulo_when_tainted_template_range_with_percent_and_param_not_str_then_tainted(self) -> None:
        self._assert_modulo_result(
            taint_escaped_template=":+-<input1>template %0.2f<input1>-+:",
            taint_escaped_parameter=math.pi,
            expected_result="template 3.14",
            escaped_expected_result=":+-<input1>template 3.14<input1>-+:",
        )

    def test_modulo_when_texts_tainted_and_contain_escape_sequences_then_result_uncorrupted(
        self,
    ) -> None:
        self._assert_modulo_result(
            taint_escaped_template=":+-<input1>template ::++--<0>my_code<0>--++::<input1>-+: %s",
            taint_escaped_parameter=":+-<input2>parameter<input2>-+: ::++--<0>my_code<0>--++::",
            expected_result="template :+-<0>my_code<0>-+: parameter :+-<0>my_code<0>-+:",
            escaped_expected_result=":+-<input1>template :+-<0>my_code<0>-+:<input1>-+: "
            ":+-<input2>parameter<input2>-+: "
            ":+-<0>my_code<0>-+:",
        )

    @pytest.mark.subprocess(env={"DD_IAST_ENABLED": "true"}, err=None)
    def test_modulo_tainted_parameter_with_literal_marker_does_not_abort(self) -> None:
        from ddtrace.appsec._iast._taint_tracking import get_ranges
        from ddtrace.appsec._iast._taint_tracking import initialize_native_state
        from tests.appsec.iast.aspects.aspect_utils import _to_tainted_string_with_origin
        from tests.appsec.iast.aspects.test_modulo_aspect_fixtures import mod
        from tests.appsec.iast.iast_utils import _end_iast_context_and_oce
        from tests.appsec.iast.iast_utils import _start_iast_context_and_oce
        from tests.utils import override_global_config

        # literal ":+-" inside tainted content used to be parsed as
        # an evidence marker by the native modulo aspect, aborting the process.
        with override_global_config(
            dict(
                _iast_enabled=True,
                _iast_is_testing=True,
                _iast_deduplication_enabled=False,
                _iast_request_sampling=100.0,
            )
        ):
            initialize_native_state()
            context_id = _start_iast_context_and_oce()
            assert context_id is not None
            try:
                parameter = _to_tainted_string_with_origin(":+-<input1>a::++--b<input1>-+:")
                result = mod.do_modulo("Hello %s", parameter)
                ranges = get_ranges(result)

                assert result == "Hello a:+-b"
                assert len(ranges) == 1
                assert ranges[0].start == len("Hello ")
                assert ranges[0].length == len("a:+-b")
                assert ranges[0].source.name == "input1"
            finally:
                _end_iast_context_and_oce()

    def test_modulo_when_parameter_value_already_present_in_template_then_range_is_correct(self) -> None:
        self._assert_modulo_result(
            taint_escaped_template="aaaaaa%saaa",
            taint_escaped_parameter="a:+-<input1>a<input1>-+:a",
            expected_result="aaaaaaaaaaaa",
            escaped_expected_result="aaaaaaa:+-<input1>a<input1>-+:aaaa",
        )


@pytest.mark.parametrize("is_tainted", [True, False])
@given(text())
def test_psycopg_queries_dump_bytes(is_tainted, string_data):
    string_data_to_bytes = string_data.encode("utf-8")
    bytes_to_test_orig = b"'%s'" % (string_data.encode("utf-8"))
    if is_tainted:
        bytes_to_test = taint_pyobject(
            pyobject=bytes_to_test_orig,
            source_name="string_data_to_bytes",
            source_value=bytes_to_test_orig,
            source_origin=OriginType.PARAMETER,
        )
    else:
        bytes_to_test = bytes_to_test_orig

    result = mod.psycopg_queries_dump_bytes((bytes_to_test,))
    assert (
        result
        == b'INSERT INTO "show_client" ("username") VALUES (\'%s\') RETURNING "show_client"."id"' % string_data_to_bytes
    )

    if is_tainted and string_data_to_bytes:
        ranges = get_tainted_ranges(result)
        assert len(ranges) == 1
        assert ranges[0].start == 47
        assert ranges[0].length == len(bytes_to_test_orig)
        assert result[ranges[0].start : (ranges[0].start + ranges[0].length)] == bytes_to_test_orig

    result = mod.psycopg_queries_dump_bytes_with_keys({b"name": bytes_to_test})
    assert (
        result
        == b'INSERT INTO "show_client" ("username") VALUES (\'%s\') RETURNING "show_client"."id"' % string_data_to_bytes
    )

    with pytest.raises(TypeError):
        mod.psycopg_queries_dump_bytes(
            (
                bytes_to_test,
                bytes_to_test,
            )
        )

    with pytest.raises(TypeError):
        _ = b'INSERT INTO "show_client" ("username") VALUES (%s) RETURNING "show_client"."id"' % ((1,))

    with pytest.raises(TypeError):
        mod.psycopg_queries_dump_bytes((1,))

    with pytest.raises(KeyError):
        _ = b'INSERT INTO "show_client" ("username") VALUES (%(name)s) RETURNING "show_client"."id"' % {
            "name": bytes_to_test
        }

    with pytest.raises(KeyError):
        mod.psycopg_queries_dump_bytes_with_keys({"name": bytes_to_test})


class TestModuloAspectEdgeCases:
    """Test cases for edge cases and various input types in the modulo aspect."""

    def test_modulo_with_dict_parameter(self):
        """Test modulo operation with a dictionary parameter."""
        result = mod.do_modulo("User: %(name)s, Age: %(age)d", {"name": "Alice", "age": 30})
        assert result == "User: Alice, Age: 30"

    def test_modulo_with_list_parameter(self):
        """Test modulo operation with a list parameter."""
        with pytest.raises(TypeError, match="not enough arguments for format string"):
            mod.do_modulo("%s %s", ["Hello", "World"])

    def test_modulo_with_generator_parameter_error(self):
        """Test modulo operation with a generator expression."""
        gen = (str(i) for i in [1, 2, 3])
        with pytest.raises(TypeError, match="not enough arguments for format string"):
            mod.do_modulo("%s %s %s", gen)

    def test_modulo_with_generator_parameter(self):
        """Test modulo operation with a generator expression."""
        gen = (str(i) for i in [1, 2, 3])
        result = mod.do_modulo("%s", gen)
        assert result.startswith("<generator object")

    def test_modulo_with_callable_parameter(self):
        """Test modulo operation with a callable parameter."""

        def get_name():
            return "Alice"

        result = mod.do_modulo_function("Hello, %s!", get_name)
        assert result == "Hello, Alice!"

    def test_modulo_with_callable_raising_exception(self):
        """Test modulo operation with a callable that raises an exception."""

        def problematic():
            raise ValueError("Simulated error")

        with pytest.raises(ValueError, match="Simulated error"):
            mod.do_modulo_function("Test: %s", problematic)

    def test_modulo_with_custom_object(self):
        """Test modulo operation with a custom object that has a __str__ method."""

        class TestObject:
            def __str__(self):
                return "TestObject string representation"

        result = mod.do_modulo_function("Object: %s", TestObject)
        assert result == "Object: TestObject string representation"

    def test_modulo_with_problematic_repr(self):
        """Test modulo operation with an object that has a problematic __repr__."""

        class MyException(Exception):
            pass

        class ProblematicRepr:
            def __repr__(self):
                raise MyException("Problematic __repr__")

        with pytest.raises(MyException, match="Problematic __repr__"):
            mod.do_modulo("Test: %s", ProblematicRepr())

    def test_modulo_with_named_placeholders(self):
        """Test modulo operation with named placeholders."""
        result = mod.do_modulo("%(greeting)s, %(name)s!", {"greeting": "Hello", "name": "World"})
        assert result == "Hello, World!"

    def test_modulo_with_mixed_positional_named_placeholders(self):
        """Test modulo operation with mixed positional and named placeholders."""
        with pytest.raises(TypeError, match="format requires a mapping"):
            mod.do_modulo("%(greeting)s, %s!", ({"greeting": "Hello"}, "World"))

    def test_modulo_with_empty_parameters(self):
        """Test modulo operation with empty parameters."""
        with pytest.raises(TypeError, match="not enough arguments for format string"):
            mod.do_modulo("Test: %s", ())

    def test_modulo_with_format_specifiers(self):
        """Test modulo operation with various format specifiers."""
        result = mod.do_modulo("Integer: %d, Float: %.2f, String: %s", (42, 3.14159, "test"))
        assert result == "Integer: 42, Float: 3.14, String: test"

    def test_modulo_with_unicode_characters(self):
        """Test modulo operation with unicode characters."""
        result = mod.do_modulo("Hello, %s!", "世界")
        assert result == "Hello, 世界!"

    def test_modulo_with_tainted_named_parameters(self, mapping_factory):
        """Test modulo operation with tainted named parameters."""
        template = "%(greeting)s, %(name)s!"
        params = mapping_factory(
            {
                "greeting": _to_tainted_string_with_origin(":+-<input1>Hello<input1>-+:"),
                "name": _to_tainted_string_with_origin(":+-<input2>World<input2>-+:"),
            }
        )
        result = mod.do_modulo(template, params)
        assert result == "Hello, World!"

        # Note: Currently, taint propagation is not fully supported for named parameters in modulo operations.
        # The taint ranges are not preserved when using named placeholders in the format string.
        # This is a known limitation that may be addressed in future updates.
        ranges = get_tainted_ranges(result)
        assert len(ranges) == 0
        # The following assertions are commented out as they would fail until named parameter taint propagation
        # is implemented
        # assert ranges[0].source.name == "input1"
        # assert ranges[1].source.name == "input2"

    def test_modulo_with_tainted_lone_surrogate_parameter(self) -> None:
        # A lone surrogate cannot be encoded to UTF-8, so the native string conversion throws.
        # The aspect must fall back to the plain result instead of aborting the process.
        clean = "Alice"
        tainted = taint_pyobject(clean, source_name="name", source_value=clean, source_origin=OriginType.BODY)
        param = add_aspect(add_aspect(tainted, " "), "\ud800bad")
        assert get_tainted_ranges(param)

        result = mod.do_modulo("Hello %s", param)

        assert result == "Hello Alice \ud800bad"

    def test_modulo_with_tainted_template_and_mapping_falls_back_cleanly(self) -> None:
        # Named placeholders with a tainted template cause native do_modulo to fail when
        # mapping args are wrapped in a tuple; the aspect must clear that internal error
        # and return the native result rather than raising SystemError.
        template = taint_pyobject(
            "Hello %(name)s", source_name="tpl", source_value="Hello %(name)s", source_origin=OriginType.BODY
        )
        result = mod.do_modulo(template, {"name": "Alice"})
        assert result == "Hello Alice"

    def test_modulo_error_has_no_ddtrace_frame_and_is_not_reported_as_ddtrace_error(self) -> None:
        with pytest.raises(TypeError, match="not enough arguments for format string") as exc_info:
            mod.do_modulo("%s %s", ("only_one",))
        exc = exc_info.value

        frames = traceback.extract_tb(exc.__traceback__)
        assert frames[-1].name == "do_modulo"
        assert all("ddtrace/" not in frame.filename.replace("\\", "/") for frame in frames)

        with mock.patch.object(telemetry_writer, "add_error_log") as add_error_log:
            with mock.patch.object(telemetry_writer, "app_shutdown") as app_shutdown:
                telemetry_writer._telemetry_excepthook(type(exc), exc, exc.__traceback__)

        add_error_log.assert_not_called()
        app_shutdown.assert_called_once()

    def test_modulo_text_subclass_custom_remainder(self) -> None:
        class MarkupLike(str):
            def __mod__(self, arg: Any) -> "MarkupLike":
                return MarkupLike(super().__mod__(html.escape(arg)))

        class RightMod(str):
            def __rmod__(self, left: Any) -> "RightMod":
                return RightMod(f"rmod:{left}:{self}")

        class RightModChild(RightMod):
            pass

        class RightModOverride(RightMod):
            def __rmod__(self, left: Any) -> "RightModOverride":
                return RightModOverride(f"override:{left}:{self}")

        class FreshRmodMeta(type):
            def __getattribute__(cls, name: str) -> Any:
                if name == "__rmod__":
                    return lambda *a: None
                return super().__getattribute__(name)

        class MetaChild(RightMod, metaclass=FreshRmodMeta):
            pass

        class DescrRmodMeta(type):
            @property
            def __rmod__(cls) -> Any:
                return lambda *a: None

        class DescrMetaChild(RightMod, metaclass=DescrRmodMeta):
            pass

        def _shared_rmod(left: Any) -> str:
            return f"static:{left}"

        class StaticRightMod(str):
            __rmod__ = staticmethod(_shared_rmod)

        class StaticRightModChild(StaticRightMod):
            __rmod__ = staticmethod(_shared_rmod)

        class ClassMethodRightMod(str):
            @classmethod
            def __rmod__(cls, left: Any) -> str:
                return f"cm:{cls.__name__}:{left}"

        class ClassMethodRightModChild(ClassMethodRightMod):
            pass

        descr_get_calls = 0

        class CountingRmodDescr:
            def __get__(self, obj: Any, owner: Any) -> Any:
                nonlocal descr_get_calls
                descr_get_calls += 1
                return lambda left: f"descr:{owner.__name__}:{left}"

        class DescrRightMod(str):
            __rmod__ = CountingRmodDescr()

        class DescrRightModChild(DescrRightMod):
            pass

        class PlainSub(str):
            pass

        tainted = taint_pyobject("<x>", source_name="q", source_value="<x>", source_origin=OriginType.PARAMETER)
        tainted_tpl = taint_pyobject("hi %s", source_name="q", source_value="hi %s", source_origin=OriginType.PARAMETER)
        res_mod = mod.do_modulo(MarkupLike("<b>%s</b>"), tainted)
        assert type(res_mod) is MarkupLike and res_mod == "<b>&lt;x&gt;</b>"
        res_rmod = mod.do_modulo(tainted_tpl, RightMod("y"))
        assert type(res_rmod) is RightMod and res_rmod == "rmod:hi %s:y"
        tpl = _to_tainted_string_with_origin(":+-<q><x><q>-+: %s")
        tainted_y = taint_pyobject("y", source_name="q", source_value="y", source_origin=OriginType.PARAMETER)
        y_ranges = get_ranges(tainted_y)

        tainted_child = RightModChild("y")
        assert taint_pyobject_with_ranges(tainted_child, y_ranges)
        tainted_override = RightModOverride("y")
        assert taint_pyobject_with_ranges(tainted_override, y_ranges)
        tainted_meta = MetaChild("y")
        assert taint_pyobject_with_ranges(tainted_meta, y_ranges)
        tainted_descr_meta = DescrMetaChild("y")
        assert taint_pyobject_with_ranges(tainted_descr_meta, y_ranges)
        tainted_static_child = StaticRightModChild("y")
        assert taint_pyobject_with_ranges(tainted_static_child, y_ranges)
        tainted_cm_child = ClassMethodRightModChild("y")
        assert taint_pyobject_with_ranges(tainted_cm_child, y_ranges)
        tainted_descr_child = DescrRightModChild("y")
        assert taint_pyobject_with_ranges(tainted_descr_child, y_ranges)
        for res, exp in (
            (mod.do_modulo(PlainSub("hi %s"), tainted), "hi :+-<q><x><q>-+:"),
            (mod.do_modulo(tpl, MarkupLike("y")), ":+-<q><x><q>-+: y"),
            (mod.do_modulo(RightMod("hi %s"), tainted), "hi :+-<q><x><q>-+:"),
            (mod.do_modulo(RightMod("hi %s"), tainted_child), "hi :+-<q>y<q>-+:"),
            (mod.do_modulo(StaticRightMod("hi %s"), tainted_static_child), "hi :+-<q>y<q>-+:"),
        ):
            assert as_formatted_evidence(res, tag_mapping_function=None) == exp

        res_rmod_override = mod.do_modulo(RightMod("hi %s"), tainted_override)
        assert type(res_rmod_override) is RightModOverride and res_rmod_override == "override:hi %s:y"
        res_meta = mod.do_modulo(RightMod("hi %s"), tainted_meta)
        assert type(res_meta) is RightMod and res_meta == "rmod:hi %s:y"
        res_descr_meta = mod.do_modulo(RightMod("hi %s"), tainted_descr_meta)
        assert type(res_descr_meta) is RightMod and res_descr_meta == "rmod:hi %s:y"

        assert mod.do_modulo(ClassMethodRightMod("hi %s"), tainted_cm_child) == "cm:ClassMethodRightModChild:hi %s"

        _ = DescrRightMod("hi %s") % DescrRightModChild("y")
        native_descr_calls = descr_get_calls
        descr_get_calls = 0
        assert mod.do_modulo(DescrRightMod("hi %s"), tainted_descr_child) == "descr:DescrRightModChild:hi %s"
        assert descr_get_calls == native_descr_calls

        class CustomBytes(bytes):
            def __mod__(self, arg: Any) -> "CustomBytes":
                return CustomBytes(b"mod:" + super().__mod__(arg))

        class RightModBytes(bytes):
            def __rmod__(self, left: Any) -> "RightModBytes":
                return RightModBytes(b"rmod:" + left + b":" + self)

        class RightModBytesOverride(RightModBytes):
            def __rmod__(self, left: Any) -> "RightModBytesOverride":
                return RightModBytesOverride(b"override:" + left + b":" + self)

        class MetaBytesChild(RightModBytes, metaclass=FreshRmodMeta):
            pass

        class PlainBytes(bytes):
            pass

        tainted_bytes = taint_pyobject(b"<x>", source_name="q", source_value=b"<x>", source_origin=OriginType.PARAMETER)
        tainted_bytes_tpl = taint_pyobject(
            b"hi %b", source_name="q", source_value=b"hi %b", source_origin=OriginType.PARAMETER
        )
        tainted_by = taint_pyobject(b"y", source_name="q", source_value=b"y", source_origin=OriginType.PARAMETER)
        by_ranges = get_ranges(tainted_by)
        res_bmod = mod.do_modulo(CustomBytes(b"hi %b"), tainted_bytes)
        assert type(res_bmod) is CustomBytes and res_bmod == b"mod:hi <x>"
        res_brmod = mod.do_modulo(tainted_bytes_tpl, RightModBytes(b"y"))
        assert type(res_brmod) is RightModBytes and res_brmod == b"rmod:hi %b:y"
        tainted_boverride = RightModBytesOverride(b"y")
        assert taint_pyobject_with_ranges(tainted_boverride, by_ranges)
        res_boverride = mod.do_modulo(RightModBytes(b"hi %b"), tainted_boverride)
        assert type(res_boverride) is RightModBytesOverride and res_boverride == b"override:hi %b:y"
        tainted_bmeta = MetaBytesChild(b"y")
        assert taint_pyobject_with_ranges(tainted_bmeta, by_ranges)
        res_bmeta = mod.do_modulo(RightModBytes(b"hi %b"), tainted_bmeta)
        assert type(res_bmeta) is RightModBytes and res_bmeta == b"rmod:hi %b:y"
        res_bplain = mod.do_modulo(PlainBytes(b"hi %b"), tainted_bytes)
        assert res_bplain == b"hi <x>" and len(get_ranges(res_bplain)) == 1

        class CustomByteArray(bytearray):
            def __mod__(self, arg: Any) -> "CustomByteArray":
                return CustomByteArray(b"mod:" + super().__mod__(arg))

        class RightModByteArray(bytearray):
            def __rmod__(self, left: Any) -> "RightModByteArray":
                return RightModByteArray(b"rmod:" + bytes(left) + b":" + bytes(self))

        class RightModByteArrayOverride(RightModByteArray):
            def __rmod__(self, left: Any) -> "RightModByteArrayOverride":
                return RightModByteArrayOverride(b"override:" + bytes(left) + b":" + bytes(self))

        class MetaByteArrayChild(RightModByteArray, metaclass=FreshRmodMeta):
            pass

        class PlainByteArray(bytearray):
            pass

        tainted_ba = taint_pyobject(
            bytearray(b"<x>"), source_name="q", source_value=bytearray(b"<x>"), source_origin=OriginType.PARAMETER
        )
        tainted_ba_tpl = taint_pyobject(
            bytearray(b"hi %b"), source_name="q", source_value=bytearray(b"hi %b"), source_origin=OriginType.PARAMETER
        )
        tainted_bay = taint_pyobject(
            bytearray(b"y"), source_name="q", source_value=bytearray(b"y"), source_origin=OriginType.PARAMETER
        )
        bay_ranges = get_ranges(tainted_bay)
        res_bamod = mod.do_modulo(CustomByteArray(b"hi %b"), tainted_ba)
        assert type(res_bamod) is CustomByteArray and res_bamod == bytearray(b"mod:hi <x>")
        res_barmod = mod.do_modulo(tainted_ba_tpl, RightModByteArray(b"y"))
        assert type(res_barmod) is RightModByteArray and res_barmod == bytearray(b"rmod:hi %b:y")
        tainted_ba_override = RightModByteArrayOverride(b"y")
        assert taint_pyobject_with_ranges(tainted_ba_override, bay_ranges)
        res_ba_override = mod.do_modulo(RightModByteArray(b"hi %b"), tainted_ba_override)
        assert type(res_ba_override) is RightModByteArrayOverride and res_ba_override == bytearray(b"override:hi %b:y")
        tainted_ba_meta = MetaByteArrayChild(b"y")
        assert taint_pyobject_with_ranges(tainted_ba_meta, bay_ranges)
        res_ba_meta = mod.do_modulo(RightModByteArray(b"hi %b"), tainted_ba_meta)
        assert type(res_ba_meta) is RightModByteArray and res_ba_meta == bytearray(b"rmod:hi %b:y")
        res_baplain = mod.do_modulo(PlainByteArray(b"hi %b"), tainted_ba)
        assert res_baplain == bytearray(b"hi <x>") and len(get_ranges(res_baplain)) == 1


@pytest.mark.parametrize("is_tainted", [True, False])
@given(text())
def test_psycopg_queries_dump_bytearray(is_tainted, string_data):
    string_data_to_bytesarray = bytearray(string_data.encode("utf-8"))
    bytesarray_to_test_orig = bytearray(b"'%s'" % (string_data.encode("utf-8")))
    if is_tainted:
        bytesarray_to_test = taint_pyobject(
            pyobject=bytesarray_to_test_orig,
            source_name="string_data_to_bytes",
            source_value=bytesarray_to_test_orig,
            source_origin=OriginType.PARAMETER,
        )
    else:
        bytesarray_to_test = bytesarray_to_test_orig

    result = mod.psycopg_queries_dump_bytearray((bytesarray_to_test,))
    assert (
        result
        == b'INSERT INTO "show_client" ("username") VALUES (\'%s\') RETURNING "show_client"."id"'
        % string_data_to_bytesarray
    )

    if is_tainted and string_data_to_bytesarray:
        ranges = get_tainted_ranges(result)
        assert len(ranges) == 1
        assert ranges[0].start == 47
        assert ranges[0].length == len(bytesarray_to_test_orig)
        assert result[ranges[0].start : (ranges[0].start + ranges[0].length)] == bytesarray_to_test_orig

    with pytest.raises(TypeError):
        mod.psycopg_queries_dump_bytearray(
            (
                bytesarray_to_test,
                bytesarray_to_test,
            )
        )

        with pytest.raises(TypeError):
            mod.psycopg_queries_dump_bytearray((1,))
