import os
import re
import time

import pytest

from ddtrace.appsec._iast._iast_request_context import get_iast_reporter
from ddtrace.appsec._iast.constants import HTML_COMMENTS_TAGS_AND_ENTITIES_REMOVE
from ddtrace.appsec._iast.constants import HTML_TAGS_AND_ENTITIES_REMOVE
from ddtrace.appsec._iast.constants import STACKTRACE_EXCEPTION_REGEX
from ddtrace.appsec._iast.constants import STACKTRACE_FILE_LINE
from ddtrace.appsec._iast.constants import VULN_STACKTRACE_LEAK
from ddtrace.appsec._iast.taint_sinks._base import VulnerabilityBase
from ddtrace.appsec._iast.taint_sinks.stacktrace_leak import _strip_html
from ddtrace.appsec._iast.taint_sinks.stacktrace_leak import check_and_report_stacktrace_leak
from ddtrace.appsec._iast.taint_sinks.stacktrace_leak import get_report_stacktrace_later
from ddtrace.appsec._iast.taint_sinks.stacktrace_leak import iast_check_stacktrace_leak
from tests.appsec.iast.iast_utils import _end_iast_context_and_oce
from tests.appsec.iast.iast_utils import _start_iast_context_and_oce


def _load_html_django_stacktrace():
    return open(os.path.join(os.path.dirname(__file__), "../fixtures/django_debug_page.html")).read()


def _load_text_stacktrace():
    return open(os.path.join(os.path.dirname(__file__), "../fixtures/plain_stacktrace.txt")).read()


def test_check_stacktrace_leak_html(iast_context_defaults):
    iast_check_stacktrace_leak(_load_html_django_stacktrace())
    span_report = get_iast_reporter()
    vulnerabilities = list(span_report.vulnerabilities)
    vulnerabilities_types = [vuln.type for vuln in vulnerabilities]
    assert len(vulnerabilities) == 1
    assert VULN_STACKTRACE_LEAK in vulnerabilities_types
    assert (
        vulnerabilities[0].evidence.value
        == 'Module: ".home.foobaruser.sources.minimal-django-example.app.py"\nException: IndexError'
    )


def test_check_stacktrace_leak_text(iast_context_defaults):
    iast_check_stacktrace_leak(_load_text_stacktrace())
    span_report = get_iast_reporter()
    vulnerabilities = list(span_report.vulnerabilities)
    vulnerabilities_types = [vuln.type for vuln in vulnerabilities]
    assert len(vulnerabilities) == 1
    assert VULN_STACKTRACE_LEAK in vulnerabilities_types
    assert (
        vulnerabilities[0].evidence.value
        == 'Module: ".usr.local.lib.python3.9.site-packages.constraints.py"\nException: ValueError'
    )


def test_stacktrace_leak_deduplication(iast_context_deduplication_enabled):
    _end_iast_context_and_oce()
    VulnerabilityBase._prepare_report._reset_cache()
    for num_vuln_expected in [1, 0, 0]:
        _start_iast_context_and_oce()
        for _ in range(0, 5):
            iast_check_stacktrace_leak(_load_text_stacktrace())

        span_report = get_iast_reporter()

        if num_vuln_expected == 0:
            assert span_report is None
        else:
            assert span_report

            assert len(span_report.vulnerabilities) == num_vuln_expected
            vulnerability = list(span_report.vulnerabilities)[0]
            assert vulnerability.type == VULN_STACKTRACE_LEAK
        _end_iast_context_and_oce()


def test_check_stacktrace_leak_text_outside_context(iast_context_deduplication_enabled):
    _end_iast_context_and_oce()
    VulnerabilityBase._prepare_report._reset_cache()
    # Report stacktrace outside the context
    iast_check_stacktrace_leak(_load_text_stacktrace())
    assert get_report_stacktrace_later() is not None
    _start_iast_context_and_oce()

    # Check the stacktrace, now with a context, like the beginning of a request
    check_and_report_stacktrace_leak()
    span_report = get_iast_reporter()
    vulnerabilities = list(span_report.vulnerabilities)
    vulnerabilities_types = [vuln.type for vuln in vulnerabilities]
    assert len(vulnerabilities) == 1
    assert VULN_STACKTRACE_LEAK in vulnerabilities_types
    assert (
        vulnerabilities[0].evidence.value
        == 'Module: ".usr.local.lib.python3.9.site-packages.constraints.py"\nException: ValueError'
    )
    assert get_report_stacktrace_later() is None
    _end_iast_context_and_oce()


@pytest.mark.parametrize(
    "body",
    [
        '<!-- unclosed\n<pre>Traceback (most recent call last):\n  File "/app/views.py", line 12, in index\n'
        "    1/0\nZeroDivisionError: division by zero</pre>",
        '<pre>Traceback (most recent call last):\n<span title="x<y">  File "/app/views.py", line 12, in index</span>\n'
        '    1/0\n<b data-cmp="a<b">ZeroDivisionError: division by zero</b></pre>',
    ],
    ids=["unclosed-comment", "lt-in-attribute"],
)
def test_check_stacktrace_leak_html_edge_cases(iast_context_defaults, body):
    iast_check_stacktrace_leak(body)
    vulnerabilities = list(get_iast_reporter().vulnerabilities)
    assert len(vulnerabilities) == 1
    assert vulnerabilities[0].evidence.value == 'Module: ".app.views.py"\nException: ZeroDivisionError'


@pytest.mark.parametrize(
    "content",
    [
        "<!-- c --><b>x</b> Traceback &#39;",
        "<b>x</b> a <!-- c --> tail &#40;",
        "a<!-->b",
        "<!-- a --> x <!-- b <i>y</i> z",
        "<p>t</p>&#62;&#x3e;",
        "no markup",
        "<b>x</b> 1 < 2",
        "<b>x</b> a <!-- b",
    ],
    ids=[
        "comment-before-tags",
        "comment-is-last-close",
        "opener-overlaps-closer",
        "closed-then-unclosed-comment",
        "entities-after-last-close",
        "no-markup",
        "unclosed-tag-at-end",
        "unclosed-comment-at-end",
    ],
)
def test_strip_html_matches_single_regex(content):
    assert _strip_html(content) == re.sub(r"<!--[\s\S]*?-->|<[^>]*>|&#\w+;", "", content)


@pytest.mark.parametrize(
    "regex", [HTML_COMMENTS_TAGS_AND_ENTITIES_REMOVE, HTML_TAGS_AND_ENTITIES_REMOVE], ids=["with-comments", "tags"]
)
@pytest.mark.parametrize(
    "body",
    ["<" * 100_000, "<!--" * 25_000, "<!--x>" * 16_000],
    ids=["open-brackets", "open-comments", "open-comments-closed-brackets"],
)
def test_html_regexes_take_linear_time(regex, body):
    start = time.perf_counter()
    regex.sub("", body)
    assert time.perf_counter() - start < 1


@pytest.mark.parametrize(
    "body",
    ["<" * 100_000, "<!--" * 25_000, "<!--x>" * 16_000, "<a" * 80_000],
    ids=["open-brackets", "open-comments", "open-comments-closed-brackets", "unclosed-tags"],
)
def test_check_stacktrace_leak_takes_linear_time(iast_context_defaults, body):
    start = time.perf_counter()
    iast_check_stacktrace_leak("Traceback (most recent call last):\n" + body)
    assert time.perf_counter() - start < 1


@pytest.mark.parametrize(
    "regex,line",
    [
        (STACKTRACE_FILE_LINE, "File " + "File a" * 15_000),
        (STACKTRACE_EXCEPTION_REGEX, "AError:" + " " * 30_000 + "x\n\n"),
    ],
    ids=["file-line", "exception-line"],
)
def test_stacktrace_line_regexes_take_linear_time(regex, line):
    start = time.perf_counter()
    regex.search(line)
    assert time.perf_counter() - start < 1
