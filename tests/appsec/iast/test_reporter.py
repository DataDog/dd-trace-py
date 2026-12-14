import os
import zlib

import pytest

from ddtrace.appsec._iast._report_types import Evidence
from ddtrace.appsec._iast._taint_tracking import OriginType
from ddtrace.appsec._iast._taint_tracking._taint_objects import taint_pyobject
from ddtrace.appsec._iast._taint_tracking.aspects import add_aspect
from ddtrace.appsec._iast._utils import _get_source_index
from ddtrace.appsec._iast._utils import _SourceIndex
from ddtrace.appsec._iast.constants import VULN_PATH_TRAVERSAL
from ddtrace.appsec._iast.constants import VULN_SQL_INJECTION
from ddtrace.appsec._iast.reporter import IastSpanReporter
from ddtrace.appsec._iast.reporter import Location
from ddtrace.appsec._iast.reporter import Source
from ddtrace.appsec._iast.reporter import Vulnerability
from ddtrace.appsec._iast.reporter import _truncate_evidence_value
from ddtrace.internal.settings.asm import config as asm_config
from tests.utils import override_global_config


def _do_assert_hash(e, f, g, e2):
    assert hash(e) == hash(e2)
    assert hash(e2) != hash(g) and hash(f) != hash(g) and hash(g) != hash(e)


def _do_assert_equality(e, f, g, e2):
    assert e == e2
    assert e2 != g and f != g and g != e


def test_evidence_hash_and_equality():
    e = Evidence(value="SomeEvidenceValue")
    f = Evidence(value="SomeEvidenceValue")
    g = Evidence(value="SomeOtherEvidenceValue")
    e2 = Evidence(value="SomeEvidenceValue")

    _do_assert_hash(e, f, g, e2)
    _do_assert_equality(e, f, g, e2)


def test_evidence_hash_and_equality_valueParts():
    e = Evidence(valueParts=[{"value": "SomeEvidenceValue"}])
    f = Evidence(valueParts=[{"value": "SomeEvidenceValue"}])
    g = Evidence(valueParts=[{"value": "SomeOtherEvidenceValue"}])
    e2 = Evidence(valueParts=[{"value": "SomeEvidenceValue"}])

    _do_assert_hash(e, f, g, e2)
    _do_assert_equality(e, f, g, e2)


def test_location_hash_and_equality():
    e = Location(path="foobar.py", line=35, spanId=123)
    f = Location(path="foobar2.py", line=35, spanId=123)
    g = Location(path="foobar.py", line=36, spanId=123)
    e2 = Location(path="foobar.py", line=35, spanId=123)

    _do_assert_hash(e, f, g, e2)
    _do_assert_equality(e, f, g, e2)


def test_vulnerability_hash_and_equality():
    ev1 = Evidence(value="SomeEvidenceValue")
    ev1bis = Evidence(value="SomeEvidenceValue")
    ev2 = Evidence(value="SomeEvidenceValue")

    loc = Location(path="foobar.py", line=35, spanId=123)

    e = Vulnerability(type="VulnerabilityType", evidence=ev1, location=loc)
    f = Vulnerability(type="VulnerabilityType", evidence=ev2, location=loc)
    g = Vulnerability(type="OtherVulnerabilityType", evidence=ev1, location=loc)
    e2 = Vulnerability(type="VulnerabilityType", evidence=ev1bis, location=loc)

    assert e.hash

    _do_assert_hash(e, f, g, e2)
    _do_assert_equality(e, f, g, e2)


def test_untrusted_deserialization_keeps_legacy_hash():
    loc = Location(path="foobar.py", line=35, spanId=123)
    vulnerability = Vulnerability(type="UNTRUSTED_DESERIALIZATION", evidence=Evidence(value="a: 1"), location=loc)

    # Same hash as findings reported before the type was renamed from UNTRUSTED_SERIALIZATION.
    legacy = zlib.crc32(b"Vulnerability(type='UNTRUSTED_SERIALIZATION', location=Location(path='foobar.py', line=35))")
    assert vulnerability.hash == legacy
    assert vulnerability.type == "UNTRUSTED_DESERIALIZATION"


def test_source_hash_and_equality():
    e = Source(origin="SomeOrigin", name="SomeName", value="SomeValue")
    f = Source(origin="SomeOtherOrigin", name="SomeName", value="SomeValue")
    g = Source(origin="SomeOrigin", name="SomeOtherName", value="SomeValue")
    e2 = Source(origin="SomeOrigin", name="SomeName", value="SomeValue")

    _do_assert_hash(e, f, g, e2)
    _do_assert_equality(e, f, g, e2)


class TestEvidenceTruncation:
    """Tests for DD_IAST_TRUNCATION_MAX_VALUE_LENGTH in Evidence values."""

    def test_get_truncation_length_from_config(self):
        """Test getting truncation length from configuration."""
        max_length = asm_config._iast_truncation_max_value_length
        # Should be either the env var value or default (250)
        assert max_length > 0
        assert isinstance(max_length, int)

    @pytest.mark.parametrize(
        "value,expected_length",
        [
            ("short", 5),  # Short string - no truncation
            ("x" * 100, 100),  # Medium string - may or may not be truncated
            ("x" * 500, None),  # Long string - will be truncated to max
        ],
    )
    def test_truncate_evidence_value(self, value, expected_length):
        """Test that _truncate_evidence_value truncates correctly."""
        max_length = asm_config._iast_truncation_max_value_length

        result = _truncate_evidence_value(value)

        assert result is not None
        assert len(result) <= max_length

        if expected_length is None:
            # Long string - should be truncated to max
            assert len(result) == max_length
        else:
            # Short/medium string - should be preserved or truncated to max
            assert len(result) == min(expected_length, max_length)

    def test_truncate_none_value(self):
        """Test that None values remain None."""
        result = _truncate_evidence_value(None)
        assert result is None

    def test_truncate_empty_string(self):
        """Test that empty strings remain empty."""
        result = _truncate_evidence_value("")
        assert result == ""

    @pytest.mark.parametrize(
        "string_length",
        [
            1,
            10,
            50,
            100,
            250,
            500,
            1000,
            10000,
        ],
    )
    def test_truncation_preserves_prefix(self, string_length):
        """Test that truncation preserves the beginning of the string."""
        max_length = asm_config._iast_truncation_max_value_length

        original = "x" * string_length
        truncated = _truncate_evidence_value(original)

        assert truncated is not None

        # Truncated value should match the prefix of original
        expected_length = min(string_length, max_length)
        assert truncated == original[:expected_length]

    def test_truncation_with_unicode(self):
        """Test truncation with unicode characters."""
        max_length = asm_config._iast_truncation_max_value_length

        # Mix of ASCII and unicode
        unicode_string = "Hello 🌍 World " * 50
        truncated = _truncate_evidence_value(unicode_string)

        assert truncated is not None
        assert len(truncated) <= max_length
        # Should preserve the beginning
        assert truncated == unicode_string[: len(truncated)]

    def test_default_truncation_length(self):
        """Test that default truncation length is 250 when env var not set."""
        # Get the current max length
        max_length = asm_config._iast_truncation_max_value_length

        # Default should be 250 unless overridden by env var
        env_value = os.environ.get("DD_IAST_TRUNCATION_MAX_VALUE_LENGTH")
        if env_value:
            assert max_length == int(env_value)
        else:
            assert max_length == 250


class TestSourceIndexAndUnredactedAttribution:
    """Tests for shared source lookup on unredacted evidence paths."""

    def test_source_index_prefers_exact_match_and_falls_back_on_none(self):
        s0 = Source(origin=OriginType.PARAMETER, name="id", value="x")
        s1 = Source(origin=OriginType.PARAMETER, name="id", value="2")
        s_cleared = Source(origin=OriginType.PARAMETER, name="cleared", value=None)
        index = _SourceIndex([s0, s1, s_cleared])

        assert index.find(Source(origin=OriginType.PARAMETER, name="id", value="x")) == 0
        assert index.find(Source(origin=OriginType.PARAMETER, name="id", value="2")) == 1
        assert index.find(Source(origin=OriginType.PARAMETER, name="id", value="other")) == -1
        assert index.find(Source(origin=OriginType.PARAMETER, name="id", value=None)) == 0
        assert index.find(Source(origin=OriginType.PARAMETER, name="cleared", value="any")) == 2
        assert _get_source_index([s0, s1], Source(origin=OriginType.PARAMETER, name="id", value="2")) == 1

    @pytest.mark.parametrize(
        "vuln_type,redaction_enabled",
        [
            (VULN_PATH_TRAVERSAL, True),
            (VULN_SQL_INJECTION, False),
        ],
        ids=["path-traversal", "redaction-disabled"],
    )
    def test_unredacted_path_attributes_same_name_distinct_value_sources(
        self, iast_context_defaults, vuln_type, redaction_enabled
    ):
        t_first = taint_pyobject(pyobject="x", source_name="id", source_value="x", source_origin=OriginType.PARAMETER)
        t_second = taint_pyobject(pyobject="2", source_name="id", source_value="2", source_origin=OriginType.PARAMETER)
        v1 = Vulnerability(
            type=vuln_type,
            evidence=Evidence(value=add_aspect("/tmp/", t_first)),
            location=Location(path="a.py", line=1, spanId=1),
        )
        v2 = Vulnerability(
            type=vuln_type,
            evidence=Evidence(value=add_aspect("/tmp/", t_second)),
            location=Location(path="a.py", line=2, spanId=1),
        )
        report = IastSpanReporter(vulnerabilities={v1, v2})
        report.add_ranges_to_evidence_and_extract_sources(v1)
        report.add_ranges_to_evidence_and_extract_sources(v2)

        with override_global_config(dict(_iast_redaction_enabled=redaction_enabled)):
            result = report.build_and_scrub_value_parts()

        assert [s["value"] for s in result["sources"]] == ["x", "2"]
        by_line = {v["location"]["line"]: v["evidence"]["valueParts"] for v in result["vulnerabilities"]}
        assert by_line[1] == [{"value": "/tmp/"}, {"value": "x", "source": 0}]
        assert by_line[2] == [{"value": "/tmp/"}, {"value": "2", "source": 1}]
