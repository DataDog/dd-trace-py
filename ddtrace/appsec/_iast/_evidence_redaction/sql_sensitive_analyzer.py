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


# PostgreSQL scan.l identifier/dollar-tag classes: ASCII letters/digits/_/($) plus all non-ASCII
# bytes (>= 0x80). Written as negated ASCII ranges to avoid CPython's ~40ms BMP charset expansion
# when compiling \u0080-\U0010FFFF at import time.
_PG_ID_START = r"[^\x00-\x40\x5b-\x5e\x60\x7b-\x7f]"  # [A-Za-z_] or >= 0x80
_PG_ID_CONT = r"[^\x00-\x23\x25-\x2f\x3a-\x40\x5b-\x5e\x60\x7b-\x7f]"  # [A-Za-z0-9_$] or >= 0x80
_PG_TAG_CONT = r"[^\x00-\x2f\x3a-\x40\x5b-\x5e\x60\x7b-\x7f]"  # [A-Za-z0-9_] or >= 0x80

PG_STRING_LITERAL = r"'[^']*(?:''[^']*)*(?P<s_close>'|\Z)"
_PG_ESCAPE_BODY = r"[^'\\]*(?:(?:\\[\s\S]|'')[^'\\]*)*(?:(?P<e_close>')|\\?\Z)"
PG_ESCAPE_STRING = rf"E'{_PG_ESCAPE_BODY}"
_PG_ESCAPE_CONTINUATION = re.compile(rf"'{_PG_ESCAPE_BODY}")
PG_QUOTED_IDENTIFIER = r'"[^"]*(?:""[^"]*)*"'
PG_IDENTIFIER = rf"{_PG_ID_START}{_PG_ID_CONT}*"
POSTGRESQL_DOLLAR_TAG = rf"\$(?:{_PG_ID_START}{_PG_TAG_CONT}*)?\$"
_POSTGRESQL_DOLLAR_TAG_LOOKAHEAD = re.compile(rf"(?=({POSTGRESQL_DOLLAR_TAG}))")
_PG_BLOCK_COMMENT_DELIM = re.compile(r"/\*|\*/")
MYSQL_STRING_LITERAL = r'"(?:\\\\"|[^"])*"|\'(?:\\\\\'|[^\'])*\''
LINE_COMMENT = r"--.*$"
PG_LINE_COMMENT = r"--[^\r\n]*"
BLOCK_COMMENT = r"/\*[\s\S]*?(?:\*/|\Z)"
PG_BLOCK_COMMENT_OPEN = r"/\*"
EXPONENT = r"(?:E[-+]?\d+[fd]?\b)?"
DECIMAL_NUMBER = r"(?:(?<!\w)\d+(?:\.\d*)?|\.\d+)"
HEX_NUMBER = r"x'[0-9a-f]+'|0x[0-9a-f]+"
BIN_NUMBER = r"b'[0-9a-f]+'|0b[0-9a-f]+"
NUMERIC_LITERAL = rf"[-+]?(?:{HEX_NUMBER}|{BIN_NUMBER}|{DECIMAL_NUMBER}{EXPONENT})"

patterns = {
    DBAPI_MYSQL: re.compile(
        f"({NUMERIC_LITERAL})|({MYSQL_STRING_LITERAL})|({LINE_COMMENT})|({BLOCK_COMMENT})", re.IGNORECASE | re.MULTILINE
    ),
    DBAPI_PSYCOPG: re.compile(
        rf"(?P<num>{NUMERIC_LITERAL})"
        rf"|(?P<esc>{PG_ESCAPE_STRING})"
        rf"|(?P<dollar>{POSTGRESQL_DOLLAR_TAG})"
        rf"|(?P<str>{PG_STRING_LITERAL})"
        rf"|(?P<qid>{PG_QUOTED_IDENTIFIER})"
        rf"|(?P<lcom>{PG_LINE_COMMENT})"
        rf"|(?P<bcom>{PG_BLOCK_COMMENT_OPEN})"
        rf"|(?P<ident>{PG_IDENTIFIER})",
        re.IGNORECASE | re.MULTILINE,
    ),
}
patterns[DBAPI_SQLITE] = patterns[DBAPI_MYSQL]
patterns[DBAPI_MARIADB] = patterns[DBAPI_MYSQL]
patterns[DBAPI_PYMYSQL] = patterns[DBAPI_MYSQL]
patterns[DBAPI_MYSQLDB] = patterns[DBAPI_MYSQL]


def _build_dollar_tag_positions(sql: str, start_pos: int) -> dict[str, list[int]]:
    positions: dict[str, list[int]] = {}
    for match in _POSTGRESQL_DOLLAR_TAG_LOOKAHEAD.finditer(sql, start_pos):
        tag = match.group(1)
        positions.setdefault(tag, []).append(match.start())
    return positions


def _analyze_postgresql(evidence_value: str) -> list[dict[str, int]]:
    pattern = patterns[DBAPI_PSYCOPG]
    tokens: list[dict[str, int]] = []
    dollar_tag_positions: Optional[dict[str, list[int]]] = None
    dollar_tag_cursors: dict[str, int] = {}
    search_from = 0
    value_len = len(evidence_value)
    escape_cont = False
    escape_cont_has_newline = False

    regex_result = pattern.search(evidence_value, search_from)
    while regex_result is not None:
        kind = regex_result.lastgroup
        start = regex_result.start()
        end = regex_result.end()

        # PostgreSQL preserves escape-string mode across newline/comment-separated '...' continuations.
        if escape_cont:
            gap = evidence_value[search_from:start]
            if gap.strip(" \t\f\v\r\n"):
                escape_cont = False
                escape_cont_has_newline = False
            else:
                if "\n" in gap or "\r" in gap:
                    escape_cont_has_newline = True
                if kind == "str" and escape_cont_has_newline:
                    cont = _PG_ESCAPE_CONTINUATION.match(evidence_value, start)
                    if cont is not None:
                        is_closed = bool(cont.group("e_close"))
                        tokens.append({"start": start + 1, "end": cont.end() - 1 if is_closed else cont.end()})
                        search_from = cont.end()
                        escape_cont = is_closed
                        escape_cont_has_newline = False
                        regex_result = pattern.search(evidence_value, search_from)
                        continue
                if kind != "lcom":
                    escape_cont = False
                    escape_cont_has_newline = False

        if kind in ("ident", "qid"):
            search_from = end
        elif kind == "dollar":
            tag = evidence_value[start:end]
            if dollar_tag_positions is None:
                dollar_tag_positions = _build_dollar_tag_positions(evidence_value, end)
            positions = dollar_tag_positions.get(tag)
            close_pos = -1
            if positions:
                cursor = dollar_tag_cursors.get(tag, 0)
                while cursor < len(positions) and positions[cursor] < end:
                    cursor += 1
                if cursor < len(positions):
                    close_pos = positions[cursor]
                    dollar_tag_cursors[tag] = cursor + 1
            if close_pos < 0:
                if end < value_len:
                    tokens.append({"start": end, "end": value_len})
                break
            tokens.append({"start": end, "end": close_pos})
            search_from = close_pos + len(tag)
        elif kind == "bcom":
            depth = 1
            for delim in _PG_BLOCK_COMMENT_DELIM.finditer(evidence_value, end):
                if delim.group() == "/*":
                    depth += 1
                else:
                    depth -= 1
                    if depth == 0:
                        tokens.append({"start": start + 2, "end": delim.start()})
                        search_from = delim.end()
                        break
            else:
                tokens.append({"start": start + 2, "end": value_len})
                break
        elif kind == "lcom":
            tokens.append({"start": start + 2, "end": end})
            search_from = end
        elif kind == "str":
            tokens.append({"start": start + 1, "end": end - 1 if regex_result.group("s_close") else end})
            search_from = end
        elif kind == "esc":
            is_closed = bool(regex_result.group("e_close"))
            tokens.append({"start": start + 2, "end": end - 1 if is_closed else end})
            search_from = end
            escape_cont = is_closed
            escape_cont_has_newline = False
        else:
            tokens.append({"start": start, "end": end})
            search_from = end

        regex_result = pattern.search(evidence_value, search_from)
    return tokens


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

    if evidence.dialect == DBAPI_PSYCOPG:
        return _analyze_postgresql(evidence_value)

    pattern = patterns.get(evidence.dialect or DBAPI_MYSQL, patterns[DBAPI_MYSQL])
    tokens: list[dict[str, int]] = []

    regex_result = pattern.search(evidence_value)
    while regex_result is not None:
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
                if evidence_value.endswith("*/", start, end):
                    end -= 2
            elif start_char == "-" and start_char == next_char:
                start += 2
            elif start_char.lower() == "q" and next_char == "'":
                start += 3
                end -= 2
        tokens.append({"start": start, "end": end})
        regex_result = pattern.search(evidence_value, regex_result.end())
    return tokens
