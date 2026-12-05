from ddtrace.appsec._asm_request_context import call_waf_callback
from ddtrace.appsec._asm_request_context import get_blocked
from ddtrace.appsec._asm_request_context import get_sqli_no_match
from ddtrace.appsec._constants import EXPLOIT_PREVENTION
from ddtrace.appsec._ddwaf import DDWafSqlTokenizer
from ddtrace.appsec._ddwaf.ddwaf_types import DDWAF_MAX_STRING_LENGTH
from ddtrace.appsec._ddwaf.ddwaf_types import DDWAF_RET_CODE
from ddtrace.appsec._rasp import _must_block
from ddtrace.appsec._rasp import get_rasp_capability
from ddtrace.contrib._events.dbapi import DbQueryEvent
from ddtrace.internal._exceptions import BlockingException
from ddtrace.internal.core.subscriber import Subscriber


_SPAN_NAME_PREFIX_TO_SQL_TOKENIZER: dict[str, DDWafSqlTokenizer] = {
    "mysql": DDWafSqlTokenizer.MYSQL,
    "oracle": DDWafSqlTokenizer.ORACLE,
    "postgres": DDWafSqlTokenizer.POSTGRESQL,
    "pymysql": DDWafSqlTokenizer.MYSQL,
    "sqlite": DDWafSqlTokenizer.SQLITE,
}

# Bounds the memory of the statements kept for one request.
_MAX_SQLI_NO_MATCH = 64


class AppSecDbApiSubscriber(Subscriber):
    event_names = (DbQueryEvent.event_name,)

    @classmethod
    def on_event(cls, event: DbQueryEvent) -> None:
        if not get_rasp_capability("sqli") or not event.query:
            return

        if isinstance(event.query, str):
            query = event.query
        else:
            # Best effort, so that the query is always inspected: undecodable bytes are replaced, and the query is
            # read as UTF-8 when the connection encoding cannot be resolved.
            try:
                encoding = event.get_encoding() if event.get_encoding else None
                # PostgreSQL reports SQL_ASCII as ascii, but it leaves the application's byte encoding unspecified.
                if encoding == "ascii":
                    encoding = "utf-8"
                query = str(event.query, encoding or "utf-8", "replace")
            except Exception:
                query = str(event.query, "utf-8", "replace")

        dialect = _SPAN_NAME_PREFIX_TO_SQL_TOKENIZER.get(event.span_name_prefix, DDWafSqlTokenizer.GENERIC).value
        # Encoded once, as the WAF binding does, so that the key is the part of the WAF input that the WAF reads.
        statement = query.encode("utf-8", "ignore")
        checked = (statement[:DDWAF_MAX_STRING_LENGTH], dialect)
        # Taken before the check: if new request data resets the set meanwhile, the result goes to the old one.
        no_match = get_sqli_no_match()
        if checked in no_match:
            return

        result = call_waf_callback(
            {
                EXPLOIT_PREVENTION.ADDRESS.SQLI: statement,
                EXPLOIT_PREVENTION.ADDRESS.SQLI_TYPE: dialect,
            },
            crop_trace="on_event",
            rule_type=EXPLOIT_PREVENTION.TYPE.SQLI,
        )
        if result and _must_block(result.actions):
            raise BlockingException(get_blocked(), EXPLOIT_PREVENTION.BLOCKING, EXPLOIT_PREVENTION.TYPE.SQLI, query)
        # A check that timed out is kept too: checking the same inputs again would stop at about the same point.
        if result is not None and result.return_code == DDWAF_RET_CODE.DDWAF_OK and len(no_match) < _MAX_SQLI_NO_MATCH:
            no_match.add(checked)
