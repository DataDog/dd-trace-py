from collections.abc import Iterator
from heapq import merge
from operator import itemgetter
import re
from typing import Optional

from ddtrace.appsec._iast._report_types import Evidence
from ddtrace.appsec._iast.constants import DBAPI_MARIADB
from ddtrace.appsec._iast.constants import DBAPI_MYSQL
from ddtrace.appsec._iast.constants import DBAPI_MYSQLDB
from ddtrace.appsec._iast.constants import DBAPI_PSYCOPG
from ddtrace.appsec._iast.constants import DBAPI_PYMYSQL
from ddtrace.appsec._iast.constants import DBAPI_SQLITE
from ddtrace.internal.logger import get_logger


log = get_logger(__name__)


STRING_LITERAL = r"'(?:''|[^'])*'"
_MYSQL_ESCAPED_LITERALS = {"'": re.compile(r"'(?:[^'\\]|\\[\s\S]|'')*'"), '"': re.compile(r'"(?:[^"\\]|\\[\s\S]|"")*"')}
SQLITE_STRING_LITERAL = rf'{STRING_LITERAL}|"(?:""|[^"])*"'
LINE_COMMENT = r"--.*$"
BLOCK_COMMENT = r"/\*[\s\S]*?\*/"
EXPONENT = r"(?:E[-+]?\d+[fd]?\b)?"
DECIMAL_NUMBER = r"(?:(?<!\w)\d+(?:\.\d*)?|\.\d+)"
HEX_NUMBER = r"x'[0-9a-f]+'|0x[0-9a-f]+"
BIN_NUMBER = r"b'[0-9a-f]+'|0b[0-9a-f]+"
NUMERIC_LITERAL = rf"[-+]?(?:{HEX_NUMBER}|{BIN_NUMBER}|{DECIMAL_NUMBER}{EXPONENT})"

_MYSQL_TOKENS_WITHOUT_BLOCK_COMMENTS = rf"({NUMERIC_LITERAL})|['\"]|({LINE_COMMENT})"
_SQLITE_TOKENS_WITHOUT_BLOCK_COMMENTS = f"({NUMERIC_LITERAL})|({SQLITE_STRING_LITERAL})|({LINE_COMMENT})"
_POSTGRESQL_TOKENS_WITHOUT_BLOCK_COMMENTS = f"({NUMERIC_LITERAL})|({STRING_LITERAL})|({LINE_COMMENT})"
# The unclosed alternative takes the rest of the query to stay linear on its own; the analyzer resumes after "/*".
_BLOCK_COMMENTS = rf"|({BLOCK_COMMENT})|(?P<unclosed>/\*[\s\S]*)"

patterns = {
    DBAPI_MYSQL: (
        re.compile(_MYSQL_TOKENS_WITHOUT_BLOCK_COMMENTS + _BLOCK_COMMENTS, re.IGNORECASE | re.MULTILINE),
        re.compile(_MYSQL_TOKENS_WITHOUT_BLOCK_COMMENTS, re.IGNORECASE | re.MULTILINE),
    ),
    DBAPI_SQLITE: (
        re.compile(_SQLITE_TOKENS_WITHOUT_BLOCK_COMMENTS + _BLOCK_COMMENTS, re.IGNORECASE | re.MULTILINE),
        re.compile(_SQLITE_TOKENS_WITHOUT_BLOCK_COMMENTS, re.IGNORECASE | re.MULTILINE),
    ),
    DBAPI_PSYCOPG: (
        re.compile(_POSTGRESQL_TOKENS_WITHOUT_BLOCK_COMMENTS + _BLOCK_COMMENTS, re.IGNORECASE | re.MULTILINE),
        re.compile(_POSTGRESQL_TOKENS_WITHOUT_BLOCK_COMMENTS, re.IGNORECASE | re.MULTILINE),
    ),
}
patterns[DBAPI_MARIADB] = patterns[DBAPI_MYSQL]
patterns[DBAPI_PYMYSQL] = patterns[DBAPI_MYSQL]
patterns[DBAPI_MYSQLDB] = patterns[DBAPI_MYSQL]


def _mysql_escaped_matches(value: str) -> Iterator[re.Match[str]]:
    return _token_matches(value, patterns[DBAPI_MYSQL], mysql_escapes=True)


def _token_matches(
    value: str, dialect_patterns: tuple[re.Pattern[str], re.Pattern[str]], *, mysql_escapes: bool = False
) -> Iterator[re.Match[str]]:
    pattern, pattern_without_block_comments = dialect_patterns
    pos = 0
    exhausted: set[str] = set()
    while match := pattern.search(value, pos):
        if match.lastgroup == "unclosed":
            # No block comment can close after an unclosed one, so stop trying them.
            pattern = pattern_without_block_comments
            pos = match.start() + 1
            continue
        pos = match.end()
        quote = value[match.start()]
        if not mysql_escapes or quote not in _MYSQL_ESCAPED_LITERALS:
            yield match
        elif quote not in exhausted:
            literal = _MYSQL_ESCAPED_LITERALS[quote].match(value, match.start())
            if literal is None:
                # No unescaped closing quote of this kind remains. Don't rescan the same suffix.
                exhausted.add(quote)
            else:
                pos = literal.end()
                yield literal


def sql_sensitive_analyzer(
    evidence: Evidence,
    name_pattern: re.Pattern[str],
    value_pattern: re.Pattern[str],
    query_string_pattern: Optional[re.Pattern[bytes]] = None,
) -> list[dict[str, int]]:
    """
    SQL sensitive analyzer for evidence redaction.

    Args:
    - evidence: The evidence to analyze
    - name_pattern: Pattern for matching sensitive names
    - value_pattern: Pattern for matching sensitive values
    - query_string_pattern: Query string obfuscation pattern (unused in SQL analyzer)

    Returns:
    - list: List of sensitive ranges to redact
    """
    evidence_value = evidence.value
    if evidence_value is None:
        return []

    pattern = patterns.get(evidence.dialect or DBAPI_MYSQL, patterns[DBAPI_MYSQL])
    if pattern is patterns[DBAPI_MYSQL]:
        # Without a backslash both MySQL interpretations use the same quoting rules as SQLite.
        ranges = _sensitive_ranges(evidence_value, _token_matches(evidence_value, patterns[DBAPI_SQLITE]))
        if "\\" in evidence_value and ("\\'" in evidence_value or '\\"' in evidence_value):
            # Only a backslash before a quote can change the boundaries. Keep both readings.
            escaped = _sensitive_ranges(evidence_value, _mysql_escaped_matches(evidence_value))
            ranges = _union_ranges(ranges, escaped)
    else:
        ranges = _sensitive_ranges(evidence_value, _token_matches(evidence_value, pattern))
    return list(ranges)


def _union_ranges(left: Iterator[dict[str, int]], right: Iterator[dict[str, int]]) -> Iterator[dict[str, int]]:
    ordered = iter(merge(left, right, key=itemgetter("start", "end")))
    current = next(ordered, None)
    if current is None:
        return
    for other in ordered:
        if other == current:
            continue
        if other["start"] < current["end"]:
            current["end"] = max(current["end"], other["end"])
        else:
            yield current
            current = other
    yield current


def _sensitive_ranges(evidence_value: str, matches: Iterator[re.Match[str]]) -> Iterator[dict[str, int]]:
    for regex_result in matches:
        start = regex_result.start()
        end = regex_result.end()
        start_char = evidence_value[start]
        if start_char == "'" or start_char == '"':
            start += 1
            end -= 1
        elif end > start + 1:
            next_char = evidence_value[start + 1]
            if start_char == "/" and next_char == "*":
                start += 2
                end -= 2
            elif start_char == "-" and start_char == next_char:
                start += 2
            elif start_char.lower() == "q" and next_char == "'":
                start += 3
                end -= 2
        yield {"start": start, "end": end}
