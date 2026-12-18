"""Unit tests for SensitiveHandler: sensitive/tainted range overlap and the default value pattern."""

import copy
import time
import tracemalloc

import pytest

from ddtrace.appsec._iast._evidence_redaction._sensitive_handler import SensitiveHandler
from ddtrace.appsec._iast._evidence_redaction.default_sensitive_analyzer import default_sensitive_analyzer
from ddtrace.appsec._iast._report_types import Evidence
from ddtrace.appsec._iast._taint_tracking import OriginType
from ddtrace.appsec._iast._taint_tracking._taint_objects import taint_pyobject
from ddtrace.appsec._iast._taint_tracking.aspects import add_aspect
from ddtrace.appsec._iast.constants import MAX_REDACTION_VALUE_LENGTH
from ddtrace.appsec._iast.constants import VULN_SQL_INJECTION
from ddtrace.appsec._iast.reporter import IastSpanReporter
from ddtrace.appsec._iast.reporter import Location
from ddtrace.appsec._iast.reporter import Source
from ddtrace.appsec._iast.reporter import Vulnerability
from ddtrace.internal.settings.asm import config as asm_config


def _make_source(name="param", value="tainted_value", origin="http.request.parameter"):
    return Source(origin=origin, name=name, value=value)


def test_default_sensitive_analyzer_without_value():
    handler = SensitiveHandler()
    assert default_sensitive_analyzer(Evidence(), handler._name_pattern, handler._value_pattern) == []


class TestSensitiveFullyInsideTainted:
    """Sensitive range is fully inside a tainted range — the credential must be redacted."""

    def test_sensitive_inside_tainted_redacts_credential(self):
        handler = SensitiveHandler()
        evidence_value = "postgresql://user:password123@host:5432/db"
        source = _make_source(name="connstr", value=evidence_value)

        tainted_ranges = [{"start": 0, "end": len(evidence_value), "source": source}]
        sensitive = [{"start": 17, "end": 28}]  # "password123"
        sources = [source]

        result = handler.to_redacted_json(
            evidence_value,
            copy.deepcopy(sensitive),
            copy.deepcopy(tainted_ranges),
            sources,
        )

        parts = result["redacted_value_parts"]
        full_text = ""
        has_redacted = False
        for part in parts:
            if part.get("redacted"):
                has_redacted = True
            if "value" in part:
                full_text += part["value"]

        assert has_redacted, "Expected at least one redacted value part"
        assert "password123" not in full_text, "Credential leaked unredacted in value parts"

    def test_multiple_sensitives_inside_single_tainted(self):
        handler = SensitiveHandler()
        evidence_value = "user=admin&password=secret123&token=abc"
        source = _make_source(name="query", value=evidence_value)

        tainted_ranges = [{"start": 0, "end": len(evidence_value), "source": source}]
        sensitive = [
            {"start": 5, "end": 10},  # "admin"
            {"start": 20, "end": 29},  # "secret123"
            {"start": 36, "end": 39},  # "abc"
        ]
        sources = [source]

        result = handler.to_redacted_json(
            evidence_value,
            copy.deepcopy(sensitive),
            copy.deepcopy(tainted_ranges),
            sources,
        )

        parts = result["redacted_value_parts"]
        full_text = ""
        for part in parts:
            if "value" in part:
                full_text += part["value"]

        assert "admin" not in full_text
        assert "secret123" not in full_text
        assert 0 in result["redacted_sources"]


class TestSensitiveSpanningTaintedBoundary:
    """Sensitive range extends beyond a tainted range — residual must still be redacted."""

    def test_sensitive_spans_past_tainted_end(self):
        handler = SensitiveHandler()
        evidence_value = "SELECT * FROM t WHERE password='secret' AND x=1"
        source = _make_source(name="input", value="secret")

        tainted_start = 31
        tainted_end = 37  # "secret"
        sensitive_start = 22
        sensitive_end = 38  # "password='secret'"

        tainted_ranges = [{"start": tainted_start, "end": tainted_end, "source": source}]
        sensitive = [{"start": sensitive_start, "end": sensitive_end}]
        sources = [source]

        result = handler.to_redacted_json(
            evidence_value,
            copy.deepcopy(sensitive),
            copy.deepcopy(tainted_ranges),
            sources,
        )

        parts = result["redacted_value_parts"]
        full_text = ""
        for part in parts:
            if "value" in part:
                full_text += part["value"]

        assert "password" not in full_text, "Sensitive prefix 'password' leaked unredacted"

    def test_sensitive_contains_tainted_range(self):
        """Sensitive range fully contains a tainted range — both pre-tainted and post-tainted
        parts of the sensitive range must be redacted.
        """
        handler = SensitiveHandler()
        evidence_value = "BEGIN password='secret123' END rest"
        source = _make_source(name="input", value="secret123")

        tainted_start = 16
        tainted_end = 25  # "secret123"
        sensitive_start = 6
        sensitive_end = 26  # "password='secret123'"

        tainted_ranges = [{"start": tainted_start, "end": tainted_end, "source": source}]
        sensitive = [{"start": sensitive_start, "end": sensitive_end}]
        sources = [source]

        result = handler.to_redacted_json(
            evidence_value,
            copy.deepcopy(sensitive),
            copy.deepcopy(tainted_ranges),
            sources,
        )

        parts = result["redacted_value_parts"]
        full_text = ""
        redacted_count = 0
        for part in parts:
            if part.get("redacted"):
                redacted_count += 1
            if "value" in part:
                full_text += part["value"]

        assert "password" not in full_text, "Sensitive prefix 'password=' leaked unredacted in value parts"
        assert "secret123" not in full_text, "Credential leaked unredacted"
        assert redacted_count >= 2, (
            f"Expected at least 2 redacted parts (pre-tainted + tainted sensitive), got {redacted_count}"
        )

    def test_sensitive_across_two_tainted_ranges(self):
        """Sensitive range starts before the first tainted range and extends into the second."""
        handler = SensitiveHandler()
        evidence_value = "key=password123&token=abc"
        source1 = _make_source(name="p1", value="password")
        source2 = _make_source(name="p2", value="123&token")

        tainted_ranges = [
            {"start": 4, "end": 12, "source": source1},  # "password"
            {"start": 12, "end": 21, "source": source2},  # "123&token"
        ]
        sensitive = [{"start": 4, "end": 15}]  # "password123"
        sources = [source1, source2]

        result = handler.to_redacted_json(
            evidence_value,
            copy.deepcopy(sensitive),
            copy.deepcopy(tainted_ranges),
            sources,
        )

        parts = result["redacted_value_parts"]
        full_text = ""
        for part in parts:
            if "value" in part:
                full_text += part["value"]

        assert "password" not in full_text, "Sensitive content leaked across tainted boundary"


class TestOverlapRedaction:
    """Regression tests for overlapping sensitive/tainted ranges and shared sources."""

    def test_sensitive_before_transformed_taint_does_not_leak(self):
        handler = SensitiveHandler()
        src = _make_source(name="user", value="world")
        sensitive = [{"start": 7, "end": 9}]  # "Be"
        tainted = [{"start": 8, "end": 10, "source": src}]  # "ea" (transformed; not in "world")

        result = handler.to_redacted_json("X-Hdr: Bearer", sensitive, tainted, [src])

        assert result["redacted_value_parts"] == [
            {"value": "X-Hdr: "},
            {"redacted": True},
            {"redacted": True, "source": 0, "pattern": "*"},
            {"value": "a", "source": 0},
            {"value": "rer"},
        ]
        assert result["redacted_sources"] == [0]
        # Caller input lists are not mutated.
        assert sensitive == [{"start": 7, "end": 9}]
        assert tainted == [{"start": 8, "end": 10, "source": src}]

    def test_multi_source_sensitive_first_redacts_matching_source(self):
        handler = SensitiveHandler()
        s0 = _make_source(name="page", value="1")
        s1 = _make_source(name="user", value="alice")

        result = handler.to_redacted_json(
            "SELECT 'alice'",
            [{"start": 7, "end": 14}],
            [{"start": 8, "end": 13, "source": s1}],
            [s0, s1],
        )

        assert result["redacted_value_parts"] == [
            {"value": "SELECT "},
            {"redacted": True},
            {"redacted": True, "source": 1, "pattern": "abcde"},
            {"redacted": True},
        ]
        assert result["redacted_sources"] == [1]
        assert s0.redacted is None
        assert s1.redacted is True

    @pytest.mark.parametrize("sensitive", [[], [{"start": 11, "end": 13}]], ids=["no-analyzer", "contained-analyzer"])
    @pytest.mark.parametrize("reverse_order", [False, True])
    def test_overlapping_tainted_ranges_preserve_sensitive_source_and_avoid_crash(self, sensitive, reverse_order):
        handler = SensitiveHandler()
        ordinary = _make_source(name="q", value="blueRED")
        secret = _make_source(name="password", value="RED")
        ranges = [
            {"start": 7, "end": 14, "source": ordinary},
            {"start": 11, "end": 14, "source": secret},
        ]
        if reverse_order:
            ranges.reverse()

        result = handler.to_redacted_json("SELECT blueRED", sensitive, ranges, [ordinary, secret])

        assert result["redacted_value_parts"] == [
            {"value": "SELECT "},
            {"value": "blue", "source": 0},
            {"redacted": True, "source": 1, "pattern": "abc"},
        ]
        # Both sources are marked so the overlapping ordinary source cannot expose "RED" in sources[].value.
        assert result["redacted_sources"] == [0, 1]

    def test_overlapping_sensitive_sources_coalesce_winner_and_mark_both_redacted(self):
        handler = SensitiveHandler()
        pwd1 = _make_source(name="password", value="ABCD")
        pwd2 = _make_source(name="secret", value="BC")

        result = handler.to_redacted_json(
            "ABCD",
            [],
            [{"start": 0, "end": 4, "source": pwd1}, {"start": 1, "end": 3, "source": pwd2}],
            [pwd1, pwd2],
        )

        assert result["redacted_value_parts"] == [{"redacted": True, "source": 0, "pattern": "abcd"}]
        assert result["redacted_sources"] == [0, 1]

    def test_touching_same_source_ranges_stay_separate(self):
        handler = SensitiveHandler()
        src = _make_source(name="q", value="ab")

        result = handler.to_redacted_json(
            "ab", [], [{"start": 0, "end": 1, "source": src}, {"start": 1, "end": 2, "source": src}], [src]
        )

        assert result["redacted_value_parts"] == [{"value": "a", "source": 0}, {"value": "b", "source": 0}]

    @pytest.mark.parametrize(
        "evidence,sensitive,tainted,expected",
        [
            ("SELECT ''", [{"start": 8, "end": 8}], [], [{"value": "SELECT '"}, {"redacted": True}, {"value": "'"}]),
            ("abcd", [{"start": 0, "end": 2}, {"start": 2, "end": 4}], [], [{"redacted": True}]),
            (
                "abc",
                [{"start": 0, "end": 2}, {"start": 2, "end": 2}],
                [],
                [{"redacted": True}, {"redacted": True}, {"value": "c"}],
            ),
            ("abc", [{"start": -5, "end": 2}, {"start": 2, "end": 1}], [], [{"redacted": True}, {"value": "c"}]),
            (
                "abc",
                [],
                [{"start": 0, "end": 2, "source": _make_source(name="missing", value="ab")}],
                [{"redacted": True}, {"value": "c"}],
            ),
        ],
    )
    def test_empty_marker_out_of_bounds_and_unresolved_source(self, evidence, sensitive, tainted, expected):
        result = SensitiveHandler().to_redacted_json(evidence, sensitive, tainted, [])
        assert result["redacted_value_parts"] == expected

    def test_empty_marker_inside_tainted_ranges(self):
        handler = SensitiveHandler()
        ordinary = _make_source(name="q", value="ab")
        res_ordinary = handler.to_redacted_json(
            "ab", [{"start": 1, "end": 1}], [{"start": 0, "end": 2, "source": ordinary}], [ordinary]
        )
        assert res_ordinary["redacted_value_parts"] == [
            {"value": "a", "source": 0},
            {"redacted": True},
            {"value": "b", "source": 0},
        ]
        assert res_ordinary["redacted_sources"] == []

        secret = _make_source(name="password", value="ab")
        res_secret = handler.to_redacted_json(
            "ab", [{"start": 1, "end": 1}], [{"start": 0, "end": 2, "source": secret}], [secret]
        )
        assert res_secret["redacted_value_parts"] == [{"redacted": True, "source": 0, "pattern": "ab"}]
        assert res_secret["redacted_sources"] == [0]

    @pytest.mark.parametrize("bounds", [(1, 1), (50, 55)], ids=["zero-length", "clipped"])
    def test_zero_length_or_clipped_sensitive_taint_still_redacts_source(self, bounds):
        src = _make_source(name="password", value="secret")
        result = SensitiveHandler().to_redacted_json(
            "SELECT 1", [], [{"start": bounds[0], "end": bounds[1], "source": src}], [src]
        )
        assert result["redacted_sources"] == [0]
        assert src.redacted is True

    def test_cleared_sensitive_name_source_keeps_none_pattern_and_conflicting_value_fails_closed(self):
        handler = SensitiveHandler()
        cleared = _make_source(name="password", value=None)
        res_cleared = handler.to_redacted_json("ab", [], [{"start": 0, "end": 2, "source": cleared}], [cleared])
        assert res_cleared["redacted_value_parts"] == [{"redacted": True, "source": 0, "pattern": "**"}]
        assert cleared.redacted is True and cleared.pattern is None

        public = _make_source(name="q", value="public")
        incoming = _make_source(name="q", value="other")
        res_conflict = handler.to_redacted_json("other", [], [{"start": 0, "end": 5, "source": incoming}], [public])
        assert res_conflict["redacted_value_parts"] == [{"redacted": True}]

    @pytest.mark.parametrize(
        "canonical_value,incoming_value,evidence,expected_parts,expected_redacted,expected_pattern",
        [
            (None, "hello", "hello", [{"value": "hello", "source": 0}], [], None),
            (
                None,
                "Bearer tok123",
                "Bearer tok123",
                [{"redacted": True, "source": 0, "pattern": "*" * 13}],
                [0],
                None,
            ),
            ("hello", None, "hello", [{"value": "hello", "source": 0}], [], None),
            (
                "Bearer tok123",
                None,
                "Bearer tok123",
                [{"redacted": True, "source": 0, "pattern": "abcdefghijklm"}],
                [0],
                "abcdefghijklm",
            ),
        ],
        ids=[
            "canonical-cleared-ordinary-incoming",
            "canonical-cleared-sensitive-incoming",
            "incoming-cleared-ordinary-canonical",
            "incoming-cleared-sensitive-canonical",
        ],
    )
    def test_cleared_value_lookup_fallback(
        self,
        canonical_value,
        incoming_value,
        evidence,
        expected_parts,
        expected_redacted,
        expected_pattern,
    ):
        handler = SensitiveHandler()
        canonical = _make_source(name="q", value=canonical_value)
        incoming = _make_source(name="q", value=incoming_value)

        result = handler.to_redacted_json(
            evidence, [], [{"start": 0, "end": len(evidence), "source": incoming}], [canonical]
        )

        assert result["redacted_value_parts"] == expected_parts
        assert result["redacted_sources"] == expected_redacted
        assert canonical.redacted is (True if expected_redacted else None)
        assert canonical.pattern == expected_pattern

    def test_sensitive_source_substring_slices_pattern_to_chunk(self):
        handler = SensitiveHandler()
        src = _make_source(name="password", value="xxsecret123")

        result = handler.to_redacted_json("SELECT secret", [], [{"start": 7, "end": 13, "source": src}], [src])

        assert result["redacted_value_parts"] == [
            {"value": "SELECT "},
            {"redacted": True, "source": 0, "pattern": "cdefgh"},
        ]
        assert result["redacted_sources"] == [0]
        assert src.pattern == "abcdefghijk"

    def test_same_name_different_value_redacts_matching_source(self):
        handler = SensitiveHandler()
        s0 = _make_source(name="id", value="x")
        s1 = _make_source(name="id", value="2")

        result = handler.to_redacted_json(
            "SELECT x, 42",
            [{"start": 10, "end": 12}],
            [{"start": 7, "end": 8, "source": s0}, {"start": 11, "end": 12, "source": s1}],
            [s0, s1],
        )

        assert result["redacted_sources"] == [1]
        assert s0.redacted is None
        assert s1.redacted is True

    def test_shared_source_redacted_across_multiple_vulnerabilities(self, iast_context_defaults):
        t1 = taint_pyobject(pyobject="QX", source_name="param", source_value="QXMN", source_origin=OriginType.PARAMETER)
        t2 = taint_pyobject(pyobject="MN", source_name="param", source_value="QXMN", source_origin=OriginType.PARAMETER)
        v1 = Vulnerability(
            type=VULN_SQL_INJECTION,
            evidence=Evidence(value=add_aspect("SELECT '", add_aspect(t1, "'"))),
            location=Location(path="a.py", line=1, spanId=1),
        )
        v2 = Vulnerability(
            type=VULN_SQL_INJECTION,
            evidence=Evidence(value=add_aspect("SELECT '", add_aspect(t2, "'"))),
            location=Location(path="a.py", line=2, spanId=1),
        )
        report = IastSpanReporter(vulnerabilities={v1, v2})
        for v in report.vulnerabilities:
            report.add_ranges_to_evidence_and_extract_sources(v)

        result = report.build_and_scrub_value_parts()

        assert len(result["sources"]) == 1
        assert result["sources"][0]["redacted"] is True
        assert "value" not in result["sources"][0]
        by_line = {v["location"]["line"]: v["evidence"]["valueParts"] for v in result["vulnerabilities"]}
        assert by_line[1] == [{"value": "SELECT '"}, {"redacted": True, "source": 0, "pattern": "ab"}, {"value": "'"}]
        assert by_line[2] == [{"value": "SELECT '"}, {"redacted": True, "source": 0, "pattern": "cd"}, {"value": "'"}]
        assert all(v.evidence._ranges == [] for v in report.vulnerabilities)


_JWT = (
    "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9"
    ".eyJzdWIiOiIxMjM0NTY3ODkwIiwibmFtZSI6IkpvaG4gRG9lIiwiaWF0IjoxNTE2MjM5MDIyfQ"
    ".SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
)


class TestJwtValuePattern:
    """The JWT branch of the default value pattern detects tokens in linear time."""

    def test_default_value_pattern_uses_linear_jwt_branch(self):
        pattern = asm_config._iast_redaction_value_pattern
        assert r"ey[I-L][\w=-]+\.ey[I-L]" not in pattern
        assert r"ey[I-L](?:(?!ey[I-L][\w=-])[\w=-])+\.ey[I-L][\w=-]+(\.[\w.+\/=-]+)?" in pattern

    @pytest.mark.parametrize(
        "value",
        [
            _JWT,
            _JWT.rsplit(".", 1)[0],
            _JWT.rsplit(".", 1)[0] + ".",
            "EYJA.EYLB",
            "Bearer " + _JWT,
            "a=1&jwt=" + _JWT + "&b=2",
            '{"id_token":"' + _JWT + '"}',
            "line1\n" + _JWT + "\nline3",
            "x" + _JWT,
            "eyJaeyJb.eyJc",
            "eyJZLeyj.EYLay",
        ],
        ids=[
            "three-segments",
            "two-segments",
            "trailing-dot",
            "upper-case",
            "bearer",
            "query",
            "json",
            "lines",
            "glued",
            "header-with-inner-start",
            "header-ending-in-start",
        ],
    )
    def test_jwt_value_is_sensitive(self, value):
        handler = SensitiveHandler()
        assert handler.is_sensible_value(value)
        ranges = default_sensitive_analyzer(Evidence(value=value), handler._name_pattern, handler._value_pattern)
        assert ranges == [{"start": 0, "end": len(value)}]

    @pytest.mark.parametrize(
        "value",
        ["eyJ" * 1000, "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9", "eyJabc.notjwt", "hello world"],
        ids=["repeated-header-start", "header-only", "second-segment-not-jwt", "plain-text"],
    )
    def test_non_jwt_value_is_not_sensitive(self, value):
        handler = SensitiveHandler()
        assert not handler.is_sensible_value(value)
        assert default_sensitive_analyzer(Evidence(value=value), handler._name_pattern, handler._value_pattern) == []

    # Both sizes stay within MAX_REDACTION_VALUE_LENGTH so the JWT pattern runs. Bounds sit well above the
    # linear pattern (about 1 ms) and below the old quadratic one (about 0.1 s and 0.4 s locally).
    @pytest.mark.parametrize("size,bound", [(16_384, 0.05), (32_768, 0.2)], ids=["16384", "32768"])
    def test_jwt_value_redaction_takes_linear_time(self, size, bound):
        handler = SensitiveHandler()
        value = ("eyJ" * (size // 3 + 1))[:size]
        start = time.perf_counter()
        handler.is_sensible_value(value)
        default_sensitive_analyzer(Evidence(value=value), handler._name_pattern, handler._value_pattern)
        assert time.perf_counter() - start < bound

    def test_value_over_max_length_is_redacted_without_regex(self):
        handler = SensitiveHandler()
        value = "eyJ" + "a" * MAX_REDACTION_VALUE_LENGTH
        tracemalloc.start()
        try:
            assert handler.is_sensible_value(value)
            ranges = default_sensitive_analyzer(Evidence(value=value), handler._name_pattern, handler._value_pattern)
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        assert ranges == [{"start": 0, "end": len(value)}]
        # The value pattern would allocate several MiB on this input; skipping it keeps the peak small.
        assert peak < 1024 * 1024

    def test_value_at_max_length_still_uses_regex(self):
        handler = SensitiveHandler()
        assert not handler.is_sensible_value("a" * MAX_REDACTION_VALUE_LENGTH)
