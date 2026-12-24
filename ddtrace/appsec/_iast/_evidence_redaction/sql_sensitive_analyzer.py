import re
from typing import NamedTuple
from typing import Optional

from ddtrace.appsec._iast._report_types import Evidence
from ddtrace.appsec._iast.constants import DBAPI_MARIADB
from ddtrace.appsec._iast.constants import DBAPI_MYSQL
from ddtrace.appsec._iast.constants import DBAPI_MYSQLDB
from ddtrace.appsec._iast.constants import DBAPI_PSYCOPG
from ddtrace.appsec._iast.constants import DBAPI_PYMYSQL
from ddtrace.appsec._iast.constants import DBAPI_SQLITE


EXPONENT = r"(?:E[-+]?\d+[fd]?\b)?"
DECIMAL_NUMBER = r"(?:(?<!\w)\d+(?:\.\d*)?|\.\d+)"
HEX_NUMBER = r"x'[0-9a-f]+'|0x[0-9a-f]+"
BIN_NUMBER = r"b'[0-9a-f]+'|0b[0-9a-f]+"
NUMERIC_LITERAL = rf"[-+]?(?:{HEX_NUMBER}|{BIN_NUMBER}|{DECIMAL_NUMBER}{EXPONENT})"

_IDENT_START = r"[A-Za-z_\x80-\U0010ffff]"
_IDENT_CONT = r"[A-Za-z0-9_\x80-\U0010ffff]"
_DOLLAR_TAG_PATTERN = rf"\$(?:{_IDENT_START}{_IDENT_CONT}*)?\$"

_NUMBER = re.compile(NUMERIC_LITERAL, re.IGNORECASE)
_IDENT_SQL = re.compile(rf"{_IDENT_START}{_IDENT_CONT}*")
_IDENT_PG = re.compile(rf"{_IDENT_START}[A-Za-z0-9_$\x80-\U0010ffff]*")
_DOLLAR_TAG = re.compile(_DOLLAR_TAG_PATTERN)
_ORACLE_CLOSERS = {"<": ">", "(": ")", "{": "}", "[": "]"}


class _Dialect(NamedTuple):
    ident_rx: re.Pattern[str]
    string_quotes: tuple[str, ...]
    ident_quotes: tuple[str, ...] = ('"',)
    backslash_escapes: bool = False
    conservative_backslash: bool = False
    hash_comments: bool = False
    postgres: bool = False
    oracle: bool = False


_ANSI = _Dialect(_IDENT_SQL, ("'",))
_MYSQL = _Dialect(_IDENT_SQL, ("'", '"'), ("`",), backslash_escapes=True, hash_comments=True)
_SQLITE = _Dialect(_IDENT_SQL, ("'", '"'), ("`",), conservative_backslash=True)
_POSTGRES = _Dialect(_IDENT_PG, ("'",), postgres=True)
_ORACLE = _Dialect(_IDENT_SQL, ("'",), oracle=True)

_DIALECTS = {
    DBAPI_MYSQL: _MYSQL,
    DBAPI_MARIADB: _MYSQL,
    DBAPI_PYMYSQL: _MYSQL,
    DBAPI_MYSQLDB: _MYSQL,
    DBAPI_SQLITE: _SQLITE,
    DBAPI_PSYCOPG: _POSTGRES,
    "postgres": _POSTGRES,
    "postgresql": _POSTGRES,
    "oracle": _ORACLE,
}


def _find_closing_quote(
    value: str,
    body_start: int,
    quote: str,
    *,
    backslash_escapes: bool = False,
    conservative_backslash: bool = False,
) -> int:
    """Return the index of the closing quote, or -1 if unterminated or ambiguous."""
    n = len(value)
    i = body_start
    while True:
        q = value.find(quote, i)
        if q == -1:
            return -1
        if backslash_escapes or conservative_backslash:
            bs = q
            while bs > body_start and value[bs - 1] == "\\":
                bs -= 1
            if (q - bs) % 2 == 1:
                if conservative_backslash:
                    # Odd backslashes before a closing quote are ambiguous across modes; fail closed.
                    return -1
                i = q + 1
                continue
        if q + 1 < n and value[q + 1] == quote:
            i = q + 2
            continue
        return q


def _scan(value: str, dialect: _Dialect) -> list[dict[str, int]]:
    """Single-pass linear scanner extracting sensitive literal and comment body ranges."""
    n = len(value)
    ranges: list[dict[str, int]] = []
    block_comments_exhausted = False
    i = 0

    while i < n:
        c = value[i]

        if (c == "-" and value.startswith("--", i)) or (c == "#" and dialect.hash_comments):
            body_start = i + (2 if c == "-" else 1)
            end = value.find("\n", body_start)
            if end == -1:
                end = n
            ranges.append({"start": body_start, "end": end})
            i = end
            continue

        if c == "/" and value.startswith("/*", i):
            if block_comments_exhausted:
                i += 2
                continue
            close = value.find("*/", i + 2)
            if close == -1:
                # No block comment can close after this point; resume scanning literals after "/*".
                block_comments_exhausted = True
                i += 2
            else:
                ranges.append({"start": i + 2, "end": close})
                i = close + 2
            continue

        if c == "$" and dialect.postgres:
            tag_match = _DOLLAR_TAG.match(value, i)
            if tag_match is None:
                i += 1
                continue
            tag = tag_match[0]
            body_start = tag_match.end()
            close = value.find(tag, body_start)
            if close == -1:
                ranges.append({"start": i, "end": n})
                break
            ranges.append({"start": body_start, "end": close})
            i = close + len(tag)
            continue

        if c in dialect.ident_quotes:
            close = _find_closing_quote(value, i + 1, c)
            if close == -1:
                # Unclosed quoted identifier cannot be parsed reliably; fail closed to EOF.
                ranges.append({"start": i, "end": n})
                break
            i = close + 1
            continue

        if c in dialect.string_quotes:
            close = _find_closing_quote(
                value,
                i + 1,
                c,
                backslash_escapes=dialect.backslash_escapes,
                conservative_backslash=dialect.conservative_backslash,
            )
            if close == -1:
                # Mask unterminated string literals raw to the end of the evidence.
                ranges.append({"start": i, "end": n})
                break
            ranges.append({"start": i + 1, "end": close})
            i = close + 1
            continue

        if (ident := dialect.ident_rx.match(value, i)) is not None:
            if ident.end() == i + 1 and i + 1 < n and value[i + 1] == "'":
                if c in ("x", "X", "b", "B") and (num := _NUMBER.match(value, i)) is not None:
                    ranges.append({"start": i, "end": num.end()})
                    i = num.end()
                    continue
                if dialect.postgres and c in ("e", "E"):
                    close = _find_closing_quote(value, i + 2, "'", backslash_escapes=True)
                    if close == -1:
                        ranges.append({"start": i, "end": n})
                        break
                    ranges.append({"start": i + 2, "end": close})
                    i = close + 1
                    continue
                if dialect.oracle and c in ("q", "Q") and i + 2 < n and value[i + 2] not in (" ", "\t", "\r", "\n"):
                    closer = _ORACLE_CLOSERS.get(value[i + 2], value[i + 2])
                    close = value.find(closer + "'", i + 3)
                    if close == -1:
                        ranges.append({"start": i, "end": n})
                        break
                    ranges.append({"start": i + 3, "end": close})
                    i = close + 2
                    continue
            i = ident.end()
            continue

        if ("0" <= c <= "9" or c in ("-", "+", ".")) and (num := _NUMBER.match(value, i)) is not None:
            ranges.append({"start": i, "end": num.end()})
            i = num.end()
            continue

        i += 1

    return ranges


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
    value = evidence.value
    if not value:
        return []
    dialect = _DIALECTS.get((evidence.dialect or "").lower(), _ANSI)
    return _scan(value, dialect)
