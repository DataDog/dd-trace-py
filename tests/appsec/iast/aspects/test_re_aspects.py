import re
import typing

import pytest

from ddtrace.appsec._iast._taint_tracking import OriginType
from ddtrace.appsec._iast._taint_tracking import Source
from ddtrace.appsec._iast._taint_tracking import TaintRange
from ddtrace.appsec._iast._taint_tracking import aspects
from ddtrace.appsec._iast._taint_tracking._context import finish_request_context
from ddtrace.appsec._iast._taint_tracking._taint_objects import taint_pyobject
from ddtrace.appsec._iast._taint_tracking._taint_objects_base import get_tainted_ranges
from ddtrace.appsec._iast._taint_tracking._taint_objects_base import is_pyobject_tainted
from ddtrace.appsec._iast._taint_tracking.aspects import add_aspect
from ddtrace.appsec._iast._taint_tracking.aspects import index_aspect
from ddtrace.appsec._iast._taint_tracking.aspects import re_expand_aspect
from ddtrace.appsec._iast._taint_tracking.aspects import re_findall_aspect
from ddtrace.appsec._iast._taint_tracking.aspects import re_finditer_aspect
from ddtrace.appsec._iast._taint_tracking.aspects import re_fullmatch_aspect
from ddtrace.appsec._iast._taint_tracking.aspects import re_group_aspect
from ddtrace.appsec._iast._taint_tracking.aspects import re_groups_aspect
from ddtrace.appsec._iast._taint_tracking.aspects import re_match_aspect
from ddtrace.appsec._iast._taint_tracking.aspects import re_search_aspect
from ddtrace.appsec._iast._taint_tracking.aspects import re_sub_aspect
from ddtrace.appsec._iast._taint_tracking.aspects import re_subn_aspect
from ddtrace.appsec._iast._taint_tracking.aspects import split_aspect
from ddtrace.appsec._iast_context import IAST_CONTEXT
from ddtrace.appsec._iast_context import _get_iast_context_id
from tests.appsec.iast.iast_utils import _iast_patched_module


mod = _iast_patched_module("benchmarks.bm.iast_fixtures.str_methods_py3")


def test_re_findall_aspect_tainted_string():
    tainted_foobarbaz = taint_pyobject(
        pyobject="/foo/bar/baaz.jpeg",
        source_name="test_re_findall_aspect_tainted_string",
        source_value="/foo/bar/baaz.jpeg",
        source_origin=OriginType.PARAMETER,
    )

    re_slash = re.compile(r"[/.][a-z]*")

    added = add_aspect("/polompos/pok.jpeg", tainted_foobarbaz)
    res_list = re_findall_aspect(None, 1, re_slash, added)
    assert res_list == ["/polompos", "/pok", ".jpeg", "/foo", "/bar", "/baaz", ".jpeg"]
    for i in res_list:
        assert get_tainted_ranges(i) == [
            TaintRange(0, len(i), Source("test_re_sub_aspect_tainted_string", tainted_foobarbaz, OriginType.PARAMETER)),
        ]


def test_re_findall_aspect_not_tainted():
    not_tainted_foobarbaz = "/foo/bar/baaz.jpeg"

    re_slash = re.compile(r"[/.][a-z]*")

    res_list = re_findall_aspect(None, 1, re_slash, not_tainted_foobarbaz)
    assert res_list == ["/foo", "/bar", "/baaz", ".jpeg"]
    for i in res_list:
        assert not is_pyobject_tainted(i)


def test_re_sub_aspect_tainted_string():
    tainted_foobarbaz = taint_pyobject(
        pyobject="/foo/bar/baz.jpg",
        source_name="test_re_sub_aspect_tainted_string",
        source_value="/foo/bar/baz.jpg",
        source_origin=OriginType.PARAMETER,
    )

    re_slash = re.compile(r"/")

    added = add_aspect("/polompos/pok", tainted_foobarbaz)
    res_str = re_sub_aspect(None, 1, re_slash, "_", added)
    assert res_str == "_polompos_pok_foo_bar_baz.jpg"
    assert get_tainted_ranges(res_str) == [
        TaintRange(
            13, len(res_str), Source("test_re_sub_aspect_tainted_string", tainted_foobarbaz, OriginType.PARAMETER)
        ),
    ]


def test_re_sub_aspect_tainted_string_wrong_expression():
    tainted_foobarbaz = taint_pyobject(
        pyobject="test [1]",
        source_name="test_re_sub_aspect_tainted_string",
        source_value="/foo/bar/baz.jpg",
        source_origin=OriginType.PARAMETER,
    )

    re_slash = re.compile(r".*\d]")
    res_no_tainted = re_slash.sub("", tainted_foobarbaz)
    # this function raises:
    # copy_and_shift_ranges_from_strings(string, result, 0, len(result))
    # ValueError: Error: Length cannot be set to 0.
    res_str = re_sub_aspect(None, 1, re_slash, "", tainted_foobarbaz)
    assert res_str == res_no_tainted


def test_re_sub_aspect_tainted_repl():
    tainted___ = taint_pyobject(
        pyobject="___",
        source_name="test_re_sub_aspect_tainted_repl",
        source_value="___",
        source_origin=OriginType.PARAMETER,
    )

    re_slash = re.compile(r"/")

    res_str = re_sub_aspect(None, 1, re_slash, tainted___, "foo/bar/baz")
    assert res_str == "foo___bar___baz"
    assert get_tainted_ranges(res_str) == [
        TaintRange(0, len(res_str), Source("test_re_sub_aspect_tainted_repl", tainted___, OriginType.PARAMETER)),
    ]


def test_re_sub_aspect_not_tainted():
    not_tainted___ = "___"
    re_slash = re.compile(r"/")
    res_str = re_sub_aspect(None, 1, re_slash, not_tainted___, "foo/bar/baz")
    assert res_str == "foo___bar___baz"
    assert not is_pyobject_tainted(res_str)


def test_re_subn_aspect_tainted_string():
    tainted_foobarbaz = taint_pyobject(
        pyobject="/foo/bar/baz.jpg",
        source_name="test_re_subn_aspect_tainted_string",
        source_value="/foo/bar/baz.jpg",
        source_origin=OriginType.PARAMETER,
    )

    re_slash = re.compile(r"/")

    res_str, number = re_subn_aspect(None, 1, re_slash, "_", tainted_foobarbaz)
    assert res_str == "_foo_bar_baz.jpg"
    assert number == 3
    assert get_tainted_ranges(res_str) == [
        TaintRange(
            0, len(res_str), Source("test_re_subn_aspect_tainted_string", tainted_foobarbaz, OriginType.PARAMETER)
        ),
    ]


def test_re_subn_aspect_tainted_repl():
    tainted___ = taint_pyobject(
        pyobject="___",
        source_name="test_re_subn_aspect_tainted_repl",
        source_value="___",
        source_origin=OriginType.PARAMETER,
    )

    re_slash = re.compile(r"/")

    res_str, number = re_subn_aspect(None, 1, re_slash, tainted___, "foo/bar/baz")
    assert res_str == "foo___bar___baz"
    assert number == 2
    assert get_tainted_ranges(res_str) == [
        TaintRange(0, len(res_str), Source("test_re_subn_aspect_tainted_repl", tainted___, OriginType.PARAMETER)),
    ]


def test_re_subn_aspect_not_tainted():
    not_tainted___ = "___"
    re_slash = re.compile(r"/")
    res_str, number = re_subn_aspect(None, 1, re_slash, not_tainted___, "foo/bar/baz")
    assert res_str == "foo___bar___baz"
    assert number == 2
    assert not is_pyobject_tainted(res_str)


@pytest.mark.parametrize("aspect, expected", [(re_sub_aspect, "baz bar"), (re_subn_aspect, ("baz bar", 1))])
def test_re_sub_survives_request_completion(monkeypatch, aspect, expected):
    value = taint_pyobject("foo bar", "name", "foo bar")
    context_id = _get_iast_context_id()
    assert is_pyobject_tainted(value)

    def finish_after_positive_check(obj):
        tainted = is_pyobject_tainted(obj)
        if tainted:
            # Another execution can finish the request while this one keeps its ID.
            finish_request_context(context_id)
        return tainted

    monkeypatch.setattr(aspects, "is_pyobject_tainted", finish_after_positive_check)
    assert aspect(None, 1, re, "foo", "baz", value) == expected
    assert _get_iast_context_id() == context_id


def test_re_split_aspect_not_tainted_re_object():
    not_tainted_foobarbaz = "/foo/bar/baz.jpg"

    re_slash = re.compile(r"/")

    res_list = split_aspect(None, 1, re_slash, not_tainted_foobarbaz)
    assert res_list == ["", "foo", "bar", "baz.jpg"]
    for res_str in res_list:
        assert not is_pyobject_tainted(res_str)


def test_re_split_aspect_not_tainted_re_module():
    not_tainted_foobarbaz = "/foo/bar/baz.jpg"

    res_list = split_aspect(None, 1, re, r"/", not_tainted_foobarbaz)
    assert res_list == ["", "foo", "bar", "baz.jpg"]
    for res_str in res_list:
        assert not is_pyobject_tainted(res_str)


def test_re_split_aspect_tainted_string_re_object():
    tainted_foobarbaz = taint_pyobject(
        pyobject="/foo/bar/baz.jpg",
        source_name="test_re_split_aspect_tainted_string",
        source_value="/foo/bar/baz.jpg",
        source_origin=OriginType.PARAMETER,
    )

    re_slash = re.compile(r"/")

    res_list = split_aspect(None, 1, re_slash, tainted_foobarbaz)
    assert res_list == ["", "foo", "bar", "baz.jpg"]
    for res_str in res_list:
        if len(res_str):
            assert get_tainted_ranges(res_str) == [
                TaintRange(
                    0,
                    len(res_str),
                    Source("test_re_split_aspect_tainted_string", tainted_foobarbaz, OriginType.PARAMETER),
                ),
            ]
        else:
            assert not is_pyobject_tainted(res_str)


def test_re_split_aspect_tainted_string_re_module():
    tainted_foobarbaz = taint_pyobject(
        pyobject="/foo/bar/baz.jpg",
        source_name="test_re_split_aspect_tainted_string",
        source_value="/foo/bar/baz.jpg",
        source_origin=OriginType.PARAMETER,
    )

    res_list = split_aspect(None, 1, re, r"/", tainted_foobarbaz)
    assert res_list == ["", "foo", "bar", "baz.jpg"]
    for res_str in res_list:
        if len(res_str):
            assert get_tainted_ranges(res_str) == [
                TaintRange(
                    0,
                    len(res_str),
                    Source("test_re_split_aspect_tainted_string", tainted_foobarbaz, OriginType.PARAMETER),
                ),
            ]
        else:
            assert not is_pyobject_tainted(res_str)


def test_re_match_aspect_not_tainted_re_object():
    not_tainted_isaac_newton = "Isaac Newton, physicist"

    re_obj = re.compile(r"(\w+) (\w+)")

    re_match = re_match_aspect(None, 1, re_obj, not_tainted_isaac_newton)
    result = re_groups_aspect(None, 1, re_match)
    assert result == ("Isaac", "Newton")
    for res_str in result:
        assert not is_pyobject_tainted(res_str)


def test_re_match_aspect_tainted_string_re_object():
    tainted_isaac_newton = taint_pyobject(
        pyobject="Isaac Newton, physicist",
        source_name="test_re_match_groups_aspect_tainted_string",
        source_value="Isaac Newton, physicist",
        source_origin=OriginType.PARAMETER,
    )

    re_obj = re.compile(r"(\w+) (\w+), (\w+) (\w+). (\w+) (\w+)")

    added = add_aspect("Winston Wolfe, problem solver. ", tainted_isaac_newton)
    re_match = re_match_aspect(None, 1, re_obj, added)
    result = re_groups_aspect(None, 1, re_match)
    assert result == ("Winston", "Wolfe", "problem", "solver", "Isaac", "Newton")
    for res_str in result:
        if len(res_str):
            ranges = get_tainted_ranges(res_str)
            assert ranges == [
                TaintRange(
                    0,
                    len(res_str),
                    Source("test_re_match_groups_aspect_tainted_string", tainted_isaac_newton, OriginType.PARAMETER),
                ),
            ]
        else:
            assert not is_pyobject_tainted(res_str)


def test_re_match_expand_aspect_tainted_string_re_object():
    tainted_isaac_newton = taint_pyobject(
        pyobject="Isaac Newton, physicist",
        source_name="test_re_match_group_aspect_tainted_string",
        source_value="Isaac Newton",
        source_origin=OriginType.PARAMETER,
    )

    re_obj = re.compile(r"(\w+) (\w+) (\w+) (\w+)")

    added = add_aspect("Winston Wolfe ", tainted_isaac_newton)
    re_match = re_match_aspect(None, 1, re_obj, added)
    result = re_expand_aspect(None, 1, re_match, "Name: \\1, Surname: \\2, Name: \\3, Surname: \\4")
    assert result == "Name: Winston, Surname: Wolfe, Name: Isaac, Surname: Newton"
    assert get_tainted_ranges(result) == [
        TaintRange(
            0,
            len(result),
            Source("test_re_match_group_aspect_tainted_string", tainted_isaac_newton, OriginType.PARAMETER),
        ),
    ]


def test_re_match_expand_aspect_not_tainted_re_object():
    not_tainted_isaac_newton = "Isaac Newton, physicist"

    re_obj = re.compile(r"(\w+) (\w+)")

    re_match = re_match_aspect(None, 1, re_obj, not_tainted_isaac_newton)
    result = re_expand_aspect(None, 1, re_match, "Name: \\1, Surname: \\2")
    assert result == "Name: Isaac, Surname: Newton"
    assert not is_pyobject_tainted(result)


def test_re_match_expand_aspect_tainted_template_re_object():
    re_obj = re.compile(r"(\w+) (\w+)")
    re_match = re_match_aspect(None, 1, re_obj, "Isaac Newton, physicist")

    tainted_template = taint_pyobject(
        pyobject="Name: \\1, Surname: \\2",
        source_name="test_re_match_group_aspect_tainted_string",
        source_value="Name: \\1, Surname: \\2",
        source_origin=OriginType.PARAMETER,
    )

    result = re_expand_aspect(None, 1, re_match, tainted_template)
    assert result == "Name: Isaac, Surname: Newton"
    assert get_tainted_ranges(result) == [
        TaintRange(
            0,
            len(result),
            Source("test_re_match_group_aspect_tainted_string", tainted_template, OriginType.PARAMETER),
        ),
    ]


def test_re_match_expand_aspect_not_tainted_template_re_object():
    re_obj = re.compile(r"(\w+) (\w+)")
    re_match = re_match_aspect(None, 1, re_obj, "Isaac Newton, physicist")

    not_tainted_template = "Name: \\1, Surname: \\2"
    result = re_expand_aspect(None, 1, re_match, not_tainted_template)
    assert result == "Name: Isaac, Surname: Newton"
    assert not is_pyobject_tainted(result)


def test_re_match_group_aspect_tainted_string_re_object():
    tainted_isaac_newton = taint_pyobject(
        pyobject="Isaac Newton, physicist",
        source_name="test_re_match_group_aspect_tainted_string",
        source_value="Isaac Newton, physicist",
        source_origin=OriginType.PARAMETER,
    )

    re_obj = re.compile(r"(\w+) (\w+), (\w+) (\w+). (\w+) (\w+), (\w+)")

    added = add_aspect("Winston Wolfe, problem solver. ", tainted_isaac_newton)
    re_match = re_match_aspect(None, 1, re_obj, added)
    result = re_group_aspect(None, 1, re_match, 1)
    assert result == "Winston"
    assert get_tainted_ranges(result) == [
        TaintRange(
            0,
            len(result),
            Source("test_re_match_group_aspect_tainted_string", tainted_isaac_newton, OriginType.PARAMETER),
        ),
    ]
    result = re_group_aspect(None, 1, re_match, 2)
    assert result == "Wolfe"
    assert get_tainted_ranges(result) == [
        TaintRange(
            0,
            len(result),
            Source("test_re_match_group_aspect_tainted_string", tainted_isaac_newton, OriginType.PARAMETER),
        ),
    ]
    result = re_group_aspect(None, 1, re_match, 3)
    assert result == "problem"
    assert get_tainted_ranges(result) == [
        TaintRange(
            0,
            len(result),
            Source("test_re_match_group_aspect_tainted_string", tainted_isaac_newton, OriginType.PARAMETER),
        ),
    ]
    result = re_group_aspect(None, 1, re_match, 4)
    assert result == "solver"
    assert get_tainted_ranges(result) == [
        TaintRange(
            0,
            len(result),
            Source("test_re_match_group_aspect_tainted_string", tainted_isaac_newton, OriginType.PARAMETER),
        ),
    ]
    result = re_group_aspect(None, 1, re_match, 5)
    assert result == "Isaac"
    assert get_tainted_ranges(result) == [
        TaintRange(
            0,
            len(result),
            Source("test_re_match_group_aspect_tainted_string", tainted_isaac_newton, OriginType.PARAMETER),
        ),
    ]
    result = re_group_aspect(None, 1, re_match, 6)
    assert result == "Newton"
    assert get_tainted_ranges(result) == [
        TaintRange(
            0,
            len(result),
            Source("test_re_match_group_aspect_tainted_string", tainted_isaac_newton, OriginType.PARAMETER),
        ),
    ]
    result = re_group_aspect(None, 1, re_match, 7)
    assert result == "physicist"
    assert get_tainted_ranges(result) == [
        TaintRange(
            0,
            len(result),
            Source("test_re_match_group_aspect_tainted_string", tainted_isaac_newton, OriginType.PARAMETER),
        ),
    ]


def test_re_match_group_aspect_not_tainted_re_object():
    not_tainted_isaac_newton = "Isaac Newton, physicist"

    re_obj = re.compile(r"(\w+) (\w+)")

    re_match = re_match_aspect(None, 1, re_obj, not_tainted_isaac_newton)
    result = re_group_aspect(None, 1, re_match, 1)
    assert result == "Isaac"
    assert not is_pyobject_tainted(result)


def test_re_search_aspect_tainted_string_re_module():
    tainted_isaac_newton = taint_pyobject(
        pyobject="Isaac Newton, physicist",
        source_name="test_re_search_group_aspect_tainted_string",
        source_value="Isaac Newton, physicist",
        source_origin=OriginType.PARAMETER,
    )

    re_search = re_search_aspect(None, 1, re, r"(\w+) (\w+)", tainted_isaac_newton)
    result = re_groups_aspect(None, 1, re_search)
    assert result == ("Isaac", "Newton")
    for res_str in result:
        if len(res_str):
            assert get_tainted_ranges(res_str) == [
                TaintRange(
                    0,
                    len(res_str),
                    Source("test_re_search_group_aspect_tainted_string", tainted_isaac_newton, OriginType.PARAMETER),
                ),
            ]
        else:
            assert not is_pyobject_tainted(res_str)


def test_re_search_aspect_tainted_bytes_re_module():
    tainted_isaac_newton = taint_pyobject(
        pyobject=b"Isaac Newton, physicist",
        source_name="test_re_search_group_aspect_tainted_string",
        source_value="Isaac Newton, physicist",
        source_origin=OriginType.PARAMETER,
    )

    re_search = re_search_aspect(None, 1, re, rb"(\w+) (\w+)", tainted_isaac_newton)
    result = re_groups_aspect(None, 1, re_search)
    assert result == (b"Isaac", b"Newton")
    for res_str in result:
        if len(res_str):
            assert get_tainted_ranges(res_str) == [
                TaintRange(
                    0,
                    len(res_str),
                    Source(
                        "test_re_search_group_aspect_tainted_string", "Isaac Newton, physicist", OriginType.PARAMETER
                    ),
                ),
            ]
        else:
            assert not is_pyobject_tainted(res_str)


def test_re_search_aspect_not_tainted_re_module():
    not_tainted_isaac_newton = "Isaac Newton, physicist"

    re_search = re_search_aspect(None, 1, re, r"(\w+) (\w+)", not_tainted_isaac_newton)
    result = re_groups_aspect(None, 1, re_search)
    assert result == ("Isaac", "Newton")
    for i in result:
        assert not is_pyobject_tainted(i)


def test_re_search_aspect_tainted_string_re_object():
    tainted_isaac_newton = taint_pyobject(
        pyobject="Isaac Newton, physicist",
        source_name="test_re_search_groups_aspect_tainted_string",
        source_value="Isaac Newton, physicist",
        source_origin=OriginType.PARAMETER,
    )

    re_obj = re.compile(r"(\w+) (\w+)")

    re_search = re_search_aspect(None, 1, re_obj, tainted_isaac_newton)
    result = re_groups_aspect(None, 1, re_search)
    assert result == ("Isaac", "Newton")
    for res_str in result:
        if len(res_str):
            assert get_tainted_ranges(res_str) == [
                TaintRange(
                    0,
                    len(res_str),
                    Source("test_re_search_groups_aspect_tainted_string", tainted_isaac_newton, OriginType.PARAMETER),
                ),
            ]
        else:
            assert not is_pyobject_tainted(res_str)


def test_re_search_aspect_not_tainted_re_object():
    not_tainted_isaac_newton = "Isaac Newton, physicist"

    re_obj = re.compile(r"(\w+) (\w+)")

    re_search = re_search_aspect(None, 1, re_obj, not_tainted_isaac_newton)
    result = re_groups_aspect(None, 1, re_search)
    assert result == ("Isaac", "Newton")
    for i in result:
        assert not is_pyobject_tainted(i)


def test_re_fullmatch_aspect_tainted_string_re_object():
    tainted_isaac_newton = taint_pyobject(
        pyobject="Isaac Newton",
        source_name="test_re_fullmatch_groups_aspect_tainted_string",
        source_value="Isaac Newton",
        source_origin=OriginType.PARAMETER,
    )

    re_obj = re.compile(r"(\w+) (\w+)")

    re_fullmatch = re_fullmatch_aspect(None, 1, re_obj, tainted_isaac_newton)
    result = re_groups_aspect(None, 1, re_fullmatch)
    assert result == ("Isaac", "Newton")
    for res_str in result:
        if len(res_str):
            assert get_tainted_ranges(res_str) == [
                TaintRange(
                    0,
                    len(res_str),
                    Source(
                        "test_re_fullmatch_groups_aspect_tainted_string", tainted_isaac_newton, OriginType.PARAMETER
                    ),
                ),
            ]
        else:
            assert not is_pyobject_tainted(res_str)


def test_re_fullmatch_aspect_not_tainted_re_object():
    not_tainted_isaac_newton = "Isaac Newton"
    re_obj = re.compile(r"(\w+) (\w+)")

    re_fullmatch = re_fullmatch_aspect(None, 1, re_obj, not_tainted_isaac_newton)
    result = re_groups_aspect(None, 1, re_fullmatch)
    assert result == ("Isaac", "Newton")
    for res_str in result:
        assert not is_pyobject_tainted(res_str)


def test_re_finditer_aspect_tainted_string():
    tainted_foobarbaz = taint_pyobject(
        pyobject="/foo/bar/baaz.jpeg",
        source_name="test_re_finditer_aspect_tainted_string",
        source_value="/foo/bar/baaz.jpeg",
        source_origin=OriginType.PARAMETER,
    )

    re_slash = re.compile(r"[/.][a-z]*")

    res_iterator = re_finditer_aspect(None, 1, re_slash, tainted_foobarbaz)
    assert isinstance(res_iterator, typing.Iterator), f"res_iterator is of type {type(res_iterator)}"
    try:
        tainted_item = next(res_iterator)
        assert get_tainted_ranges(tainted_item) == [
            TaintRange(0, 18, Source("test_re_sub_aspect_tainted_string", tainted_foobarbaz, OriginType.PARAMETER)),
        ]
    except StopIteration:
        pytest.fail("re_finditer_aspect result generator is depleted")

    for i in res_iterator:
        assert get_tainted_ranges(i) == [
            TaintRange(0, 18, Source("test_re_sub_aspect_tainted_string", tainted_foobarbaz, OriginType.PARAMETER)),
        ]


def test_re_finditer_aspect_tainted_bytes():
    tainted_multipart = taint_pyobject(
        pyobject=b' name="files"; filename="test.txt"\r\nContent-Type: text/plain',
        source_name="test_re_finditer_aspect_tainted_string",
        source_value="/foo/bar/baaz.jpeg",
        source_origin=OriginType.PARAMETER,
    )
    SPECIAL_CHARS = re.escape(b'()<>@,;:\\"/[]?={} \t')
    QUOTED_STR = rb'"(?:\\.|[^"])*"'
    VALUE_STR = rb"(?:[^" + SPECIAL_CHARS + rb"]+|" + QUOTED_STR + rb")"
    OPTION_RE_STR = rb"(?:;|^)\s*([^" + SPECIAL_CHARS + rb"]+)\s*=\s*(" + VALUE_STR + rb")"
    OPTION_RE = re.compile(OPTION_RE_STR)
    res_no_tainted = OPTION_RE.finditer(tainted_multipart)
    res_iterator = re_finditer_aspect(None, 1, OPTION_RE, tainted_multipart)
    assert isinstance(res_iterator, typing.Iterator), f"res_iterator is of type {type(res_iterator)}"

    res_list = list(res_no_tainted)
    assert res_list[0].group(0) == b' name="files"'
    assert res_list[1].group(0) == b'; filename="test.txt"'

    try:
        tainted_item = next(res_iterator)
        ranges = get_tainted_ranges(tainted_item)
        assert ranges == [
            TaintRange(0, 60, Source("test_re_sub_aspect_tainted_string", tainted_multipart, OriginType.PARAMETER)),
        ]
    except StopIteration:
        pytest.fail("re_finditer_aspect result generator is depleted")

    for i in res_iterator:
        assert i.group(0) == b'; filename="test.txt"'
        assert get_tainted_ranges(i) == [
            TaintRange(0, 60, Source("test_re_sub_aspect_tainted_string", tainted_multipart, OriginType.PARAMETER)),
        ]


def test_re_finditer_aspect_not_tainted():
    not_tainted_foobarbaz = "/foo/bar/baaz.jpeg"

    re_slash = re.compile(r"[/.][a-z]*")

    res_iterator = re_finditer_aspect(None, 1, re_slash, not_tainted_foobarbaz)
    assert isinstance(res_iterator, typing.Iterator)

    try:
        tainted_item = next(res_iterator)
        assert not is_pyobject_tainted(tainted_item)
    except StopIteration:
        pytest.fail("re_finditer_aspect result generator is finished")
    for i in res_iterator:
        assert not is_pyobject_tainted(i)


def test_re_finditer_aspect_is_lazy():
    # The aspect must not eagerly drain the underlying finditer iterator: consuming a
    # single match should not force the whole input to be scanned (memory DoS guard).
    tainted = taint_pyobject(
        pyobject="a a a a a a",
        source_name="test_re_finditer_aspect_is_lazy",
        source_value="a a a a a a",
        source_origin=OriginType.PARAMETER,
    )

    consumed = []
    pattern = re.compile(r"a")

    def spy_finditer(string):
        # Records how many matches are pulled from the underlying lazy iterator.
        for match in pattern.finditer(string):
            consumed.append(match)
            yield match

    # self (args[0]) is a real Pattern so the aspect instruments it; spy_finditer is
    # the injected original function whose consumption we observe.
    res_iterator = re_finditer_aspect(spy_finditer, 1, pattern, tainted)
    first = next(res_iterator)
    # Only the first match should have been pulled from the underlying iterator so far.
    assert len(consumed) == 1
    assert is_pyobject_tainted(first)


def test_re_match_getitem_aspect_tainted_string_re_object():
    tainted_isaac_newton = taint_pyobject(
        pyobject="Isaac Newton, physicist",
        source_name="test_re_match_groups_aspect_tainted_string",
        source_value="Isaac Newton, physicist",
        source_origin=OriginType.PARAMETER,
    )

    re_obj = re.compile(r"(\w+) (\w+)")

    re_match = re_match_aspect(None, 1, re_obj, tainted_isaac_newton)

    isaac_newton = index_aspect(re_match, 0)
    assert isaac_newton == "Isaac Newton"

    isaac = index_aspect(re_match, 1)
    assert isaac == "Isaac"

    newton = index_aspect(re_match, 2)
    assert newton == "Newton"

    assert is_pyobject_tainted(isaac_newton)
    assert is_pyobject_tainted(isaac)
    assert is_pyobject_tainted(newton)


def test_re_match_getitem_aspect_not_tainted_string_re_object():
    not_tainted_isaac_newton = "Isaac Newton, physicist"

    re_obj = re.compile(r"(\w+) (\w+)")

    re_match = re_match_aspect(None, 1, re_obj, not_tainted_isaac_newton)

    isaac_newton = index_aspect(re_match, 0)
    assert isaac_newton == "Isaac Newton"

    isaac = index_aspect(re_match, 1)
    assert isaac == "Isaac"

    newton = index_aspect(re_match, 2)
    assert newton == "Newton"

    assert not is_pyobject_tainted(isaac_newton)
    assert not is_pyobject_tainted(isaac)
    assert not is_pyobject_tainted(newton)


@pytest.mark.parametrize(
    "input_str, expected_result, tainted",
    [
        ("print('Hello, world!')", "print", True),
    ],
)
def test_match_group_complex(input_str, expected_result, tainted):
    regex = re.compile(
        r"(?<!\.)(__import__|a(?:bs|iter|ll|ny)|b(?:in|ool|reakpoint|yte(?:array|s))|c(?:allable|hr|lassmethod|"
        r"omp(?:ile|lex))|d(?:elattr|i(?:ct|r|vmod))|e(?:numerate|val)|f(?:ilter|(?:loa|orma|rozense)t)|"
        r"g(?:etattr|lobals)|h(?:as(?:attr|h)|ex)|i(?:d|n(?:(?:(?:pu)?)t)|s(?:instance|subclass)|ter)|"
        r"l(?:en|ist|ocals)|m(?:a(?:[px])|emoryview|in)|next|o(?:bject|ct|pen|rd)|p(?:ow|r(?:int|"  # codespell:ignore
        r"operty))|r(?:ange|e(?:pr|versed)|ound)|s(?:et(?:(?:attr)?)|lice|orted|t(?:aticmethod|r)|"
        r"u(?:m|per))|t(?:(?:upl|yp)e)|vars|zip)\b",
        re.MULTILINE,
    )

    matches = regex.match(input_str, 0)

    input_tainted = taint_pyobject(
        pyobject=input_str,
        source_name="test_add_aspect_tainting_left_hand",
        source_value=input_str,
        source_origin=OriginType.PARAMETER,
    )
    result = mod.do_match_group(input_tainted)
    assert result == matches.group() == expected_result
    assert is_pyobject_tainted(result) is tainted


@pytest.mark.parametrize(
    "aspect, pattern",
    [
        (re_match_aspect, rb"(\w+) (\w+)"),
        (re_search_aspect, rb"(\w+) (\w+)"),
        (re_fullmatch_aspect, rb"(\w+) (\w+), (\w+)"),
    ],
)
def test_re_aspects_tainted_bytearray_propagate_to_groups(aspect, pattern):
    """A bytearray subject is unhashable, so the Match it produces needs its own hash to be tracked."""
    tainted_isaac_newton = taint_pyobject(
        pyobject=bytearray(b"Isaac Newton, physicist"),
        source_name="test_re_aspects_tainted_bytearray",
        source_value="Isaac Newton, physicist",
        source_origin=OriginType.PARAMETER,
    )

    re_obj = re.compile(pattern)

    re_match = aspect(None, 1, re_obj, tainted_isaac_newton)
    assert re_match is not None
    assert is_pyobject_tainted(re_match)

    result = re_group_aspect(None, 1, re_match, 1)
    assert result == b"Isaac"
    assert get_tainted_ranges(result) == [
        TaintRange(
            0,
            len(result),
            Source("test_re_aspects_tainted_bytearray", "Isaac Newton, physicist", OriginType.PARAMETER),
        ),
    ]


def test_re_aspects_inactive_context_fast_path(monkeypatch):
    def _must_not_be_called(*args, **kwargs):
        raise AssertionError("taint lookup should not run when IAST context is inactive")

    monkeypatch.setattr(aspects, "is_pyobject_tainted", _must_not_be_called)
    monkeypatch.setattr(aspects, "get_tainted_ranges", _must_not_be_called)

    pattern = re.compile(r"(\w+)/(\w+)")
    match_obj = pattern.match("foo/bar")
    assert match_obj is not None

    token = IAST_CONTEXT.set(None)
    try:
        assert re_sub_aspect(None, 1, pattern, r"\2-\1", "foo/bar") == "bar-foo"
        assert re_sub_aspect(None, 1, re, r"/", "_", "foo/bar/baz") == "foo_bar_baz"
        assert re_sub_aspect(None, 1, re, r"/", "_", "foo/bar/baz", count=1) == "foo_bar/baz"

        assert re_subn_aspect(None, 1, pattern, r"\2-\1", "foo/bar") == ("bar-foo", 1)
        assert re_subn_aspect(None, 1, re, r"/", "_", "foo/bar/baz") == ("foo_bar_baz", 2)
        assert re_subn_aspect(None, 1, re, r"/", "_", "foo/bar/baz", count=1) == ("foo_bar/baz", 1)

        assert re_findall_aspect(None, 1, pattern, "foo/bar baz/qux") == [("foo", "bar"), ("baz", "qux")]
        assert re_findall_aspect(None, 1, re, r"\w+", "foo/bar") == ["foo", "bar"]

        assert [m.group(0) for m in re_finditer_aspect(None, 1, pattern, "foo/bar")] == ["foo/bar"]
        assert [m.group(0) for m in re_finditer_aspect(None, 1, re, r"\w+", "foo/bar")] == ["foo", "bar"]

        m = re_match_aspect(None, 1, pattern, "foo/bar")
        assert m is not None and m.groups() == ("foo", "bar")
        m = re_match_aspect(None, 1, re, r"(\w+)/(\w+)", "foo/bar")
        assert m is not None and m.groups() == ("foo", "bar")

        m = re_fullmatch_aspect(None, 1, pattern, "foo/bar")
        assert m is not None and m.groups() == ("foo", "bar")
        m = re_fullmatch_aspect(None, 1, re, r"(\w+)/(\w+)", "foo/bar")
        assert m is not None and m.groups() == ("foo", "bar")

        m = re_search_aspect(None, 1, pattern, "prefix foo/bar")
        assert m is not None and m.groups() == ("foo", "bar")
        m = re_search_aspect(None, 1, re, r"(\w+)/(\w+)", "prefix foo/bar")
        assert m is not None and m.groups() == ("foo", "bar")

        assert re_groups_aspect(None, 1, match_obj) == ("foo", "bar")
        assert re_groups_aspect(None, 0, match_obj) == ("foo", "bar")
        assert re_group_aspect(None, 1, match_obj, 1) == "foo"
        assert re_group_aspect(None, 0, match_obj) == "foo/bar"
        assert re_expand_aspect(None, 1, match_obj, r"\2:\1") == "bar:foo"
    finally:
        IAST_CONTEXT.reset(token)


def test_re_aspects_non_regex_receiver_with_ambiguous_bool():
    class _AmbiguousBoolResult:
        def __bool__(self):
            raise ValueError("The truth value is ambiguous")

    sentinel = _AmbiguousBoolResult()

    class _CustomReceiver:
        def sub(self, *args, **kwargs):
            return sentinel

        def subn(self, *args, **kwargs):
            return sentinel

        def findall(self, *args, **kwargs):
            return sentinel

        def finditer(self, *args, **kwargs):
            return sentinel

        def match(self, *args, **kwargs):
            return sentinel

        def fullmatch(self, *args, **kwargs):
            return sentinel

        def search(self, *args, **kwargs):
            return sentinel

        def groups(self, *args, **kwargs):
            return sentinel

        def group(self, *args, **kwargs):
            return sentinel

        def expand(self, *args, **kwargs):
            return sentinel

    receiver = _CustomReceiver()

    for inactive in (False, True):
        token = IAST_CONTEXT.set(None) if inactive else None
        try:
            assert re_sub_aspect(None, 1, receiver, "a", "b") is sentinel
            assert re_subn_aspect(None, 1, receiver, "a", "b") is sentinel
            assert re_findall_aspect(None, 1, receiver, "a") is sentinel
            assert re_finditer_aspect(None, 1, receiver, "a") is sentinel
            assert re_match_aspect(None, 1, receiver, "a") is sentinel
            assert re_fullmatch_aspect(None, 1, receiver, "a") is sentinel
            assert re_search_aspect(None, 1, receiver, "a") is sentinel
            assert re_groups_aspect(None, 1, receiver) is sentinel
            assert re_group_aspect(None, 1, receiver, 1) is sentinel
            assert re_expand_aspect(None, 1, receiver, "a") is sentinel
        finally:
            if token is not None:
                IAST_CONTEXT.reset(token)


def test_re_sub_and_subn_module_taint_propagation_with_kwargs():
    tainted = taint_pyobject("a/b/c", "src", "a/b/c", OriginType.PARAMETER)
    tainted_repl = taint_pyobject("-", "repl_src", "-", OriginType.PARAMETER)

    res_sub = re_sub_aspect(None, 1, re, "/", "_", tainted)
    assert res_sub == "a_b_c"
    assert is_pyobject_tainted(res_sub)

    res_sub_kw = re_sub_aspect(None, 1, re, "/", "_", tainted, count=1)
    assert res_sub_kw == "a_b/c"
    assert is_pyobject_tainted(res_sub_kw)

    res_sub_repl = re_sub_aspect(None, 1, re, "/", tainted_repl, "a/b/c")
    assert res_sub_repl == "a-b-c"
    assert is_pyobject_tainted(res_sub_repl)

    res_subn, count = re_subn_aspect(None, 1, re, "/", "_", tainted)
    assert (res_subn, count) == ("a_b_c", 2)
    assert is_pyobject_tainted(res_subn)

    res_subn_kw, count_kw = re_subn_aspect(None, 1, re, "/", "_", tainted, count=1)
    assert (res_subn_kw, count_kw) == ("a_b/c", 1)
    assert is_pyobject_tainted(res_subn_kw)


def test_re_aspects_fallback_orig_function_and_no_match():
    assert re_sub_aspect(re.sub, 0, "/", "_", "a/b") == "a_b"
    assert re_sub_aspect(re.sub, 0, "/", "_", "a/b", count=1) == "a_b"
    assert re_subn_aspect(re.subn, 0, "/", "_", "a/b") == ("a_b", 1)
    assert re_findall_aspect(re.findall, 0, r"\w+", "a b") == ["a", "b"]
    assert re_match_aspect(None, 1, re.compile(r"xyz"), "abc") is None
    assert re_fullmatch_aspect(None, 1, re.compile(r"xyz"), "abc") is None
    assert re_search_aspect(None, 1, re.compile(r"xyz"), "abc") is None
