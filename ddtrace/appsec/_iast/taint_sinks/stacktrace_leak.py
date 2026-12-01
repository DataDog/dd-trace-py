import os
import re
from typing import Optional
from typing import Union

from ddtrace.appsec._iast._constants import IAST_SPAN_TAGS
from ddtrace.appsec._iast._iast_request_context_base import is_iast_request_enabled
from ddtrace.appsec._iast._iast_request_context_base import set_iast_stacktrace_reported
from ddtrace.appsec._iast._logs import iast_error
from ddtrace.appsec._iast._metrics import _set_metric_iast_executed_sink
from ddtrace.appsec._iast._span_metrics import increment_iast_span_metric
from ddtrace.appsec._iast.constants import HTML_COMMENTS_TAGS_AND_ENTITIES_REMOVE
from ddtrace.appsec._iast.constants import HTML_ENTITIES_REMOVE
from ddtrace.appsec._iast.constants import HTML_TAGS_AND_ENTITIES_REMOVE
from ddtrace.appsec._iast.constants import STACKTRACE_EXCEPTION_REGEX
from ddtrace.appsec._iast.constants import STACKTRACE_FILE_LINE
from ddtrace.appsec._iast.constants import VULN_STACKTRACE_LEAK
from ddtrace.appsec._iast.taint_sinks._base import VulnerabilityBase


STACKTRACE_MARKERS = (
    "Traceback (most recent call last):",
    "Traceback <em>(most recent call last)",
    '<div class="traceback">',
)
_STACKTRACE_MARKERS_BYTES = tuple(marker.encode() for marker in STACKTRACE_MARKERS)


def has_stacktrace_marker(body: Union[bytes, bytearray]) -> bool:
    return any(marker in body for marker in _STACKTRACE_MARKERS_BYTES)


class StacktraceLeak(VulnerabilityBase):
    vulnerability_type = VULN_STACKTRACE_LEAK
    skip_location = True


def asm_report_stacktrace_leak_from_django_debug_page(exc_name: str, module: object) -> None:
    increment_iast_span_metric(IAST_SPAN_TAGS.TELEMETRY_EXECUTED_SINK, StacktraceLeak.vulnerability_type)
    _set_metric_iast_executed_sink(StacktraceLeak.vulnerability_type)
    evidence = "Module: %s\nException: %s" % (module, exc_name)
    StacktraceLeak.report(evidence_value=evidence)
    set_iast_stacktrace_reported(True)


# `werkzeug.DebugTraceback.render_debugger_html` runs outside of `iast_request_context`. Because of this, when
# this function is called, we store the result to report it in the next request when there's context and the
# span hasn't been sent yet.
REPORT_STACKTRACE_LATER: Optional[str] = None


def check_and_report_stacktrace_leak() -> None:
    report = get_report_stacktrace_later()
    if report:
        StacktraceLeak.report(evidence_value=report)
        set_report_stacktrace_later(None)


def set_report_stacktrace_later(evidence: Optional[str]) -> None:
    global REPORT_STACKTRACE_LATER
    REPORT_STACKTRACE_LATER = evidence


def get_report_stacktrace_later() -> Optional[str]:
    return REPORT_STACKTRACE_LATER


# Same output as HTML_COMMENTS_TAGS_AND_ENTITIES_REMOVE.sub("", content) in linear time; keep the 3 regexes in sync.
def _strip_html(content: str) -> str:
    last_comment_close = content.rfind("-->")
    comments_end = last_comment_close + 3 if last_comment_close >= 0 else 0
    tags_end = content.rfind(">") + 1
    return (
        HTML_COMMENTS_TAGS_AND_ENTITIES_REMOVE.sub("", content[:comments_end])
        + HTML_TAGS_AND_ENTITIES_REMOVE.sub("", content[comments_end:tags_end])
        + HTML_ENTITIES_REMOVE.sub("", content[tags_end:])
    )


def iast_check_stacktrace_leak(content: str) -> bool:
    if not content:
        return False

    try:
        # Quick check to avoid the slower operations if on stacktrace
        if not any(marker in content for marker in STACKTRACE_MARKERS):
            return False

        text = _strip_html(content)
        lines = [line.strip() for line in text.splitlines() if line.strip()]

        file_lines = []
        exception_line = ""

        for i, line in enumerate(lines):
            if line.startswith("Traceback (most recent call last):"):
                # from here until we find an exception line
                continue

            # See if this line is a "File ..." line
            m_file = STACKTRACE_FILE_LINE.match(line)
            if m_file:
                file_lines.append(m_file.groups())
                continue

            # See if this line might be the exception line
            m_exc = STACKTRACE_EXCEPTION_REGEX.match(line)
            if m_exc:
                # We consider it as the "final" exception line. Keep it.
                exception_line = m_exc.group("exc")
                # We won't break immediately because sometimes Django
                # HTML stack traces can have repeated exception lines, etc.
                # But typically the last match is the real final exception
                # We'll keep updating exception_line if we see multiple
                continue

        if not file_lines and not exception_line:
            return False

        module_path = None
        if file_lines:
            # file_lines looks like [ ("/path/to/file.py", "line_no", "funcname"), ... ]
            last_file_entry = file_lines[-1]
            module_path = last_file_entry[0]  # the path in quotes

        # Attempt to convert a path like "/myproj/foo/bar.py" into "foo.bar"
        # or "myproj.foo.bar" depending on your directory structure.
        # This is a *best effort* approach (it can be environment-specific).
        module_name = ""
        if module_path:
            mod_no_ext = re.sub(r"\.py$", "", module_path)
            parts: list[str] = []
            while True:
                head, tail = os.path.split(mod_no_ext)
                if tail:
                    parts.insert(0, tail)
                    mod_no_ext = head
                else:
                    # might still have a leftover 'head' if it’s not just root
                    break

            module_name = ".".join(parts)
            if not module_name:
                module_name = module_path  # fallback: just the path

        _set_metric_iast_executed_sink(StacktraceLeak.vulnerability_type)
        evidence = "Module: %s\nException: %s" % (module_name.strip(), exception_line.strip())
        if is_iast_request_enabled():
            return StacktraceLeak.report(evidence_value=evidence)
        set_report_stacktrace_later(evidence)
    except Exception as e:
        iast_error("propagation::sink_point::Error in iast_check_stacktrace_leak", exc=e)
    return False
