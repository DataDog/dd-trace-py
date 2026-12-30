from ddtrace.appsec._asm_request_context import call_waf_callback
from ddtrace.appsec._asm_request_context import count_sqli_skip
from ddtrace.appsec._asm_request_context import get_blocked
from ddtrace.appsec._asm_request_context import get_sqli_no_match
from ddtrace.appsec._constants import EXPLOIT_PREVENTION
from ddtrace.appsec._ddwaf import DDWafSqlTokenizer
from ddtrace.appsec._ddwaf.ddwaf_types import DDWAF_MAX_STRING_LENGTH
from ddtrace.appsec._ddwaf.ddwaf_types import DDWAF_RET_CODE
from ddtrace.appsec._rasp import _must_block
from ddtrace.appsec._rasp import get_rasp_capability
from ddtrace.internal._exceptions import BlockingException
from ddtrace.internal.core.events.database import DbQueryEvent
from ddtrace.internal.core.subscriber import Subscriber


_DB_SYSTEM_TO_SQL_TOKENIZER: dict[str, DDWafSqlTokenizer] = {
    "mariadb": DDWafSqlTokenizer.MYSQL,
    "mysql": DDWafSqlTokenizer.MYSQL,
    "oracle": DDWafSqlTokenizer.ORACLE,
    "postgresql": DDWafSqlTokenizer.POSTGRESQL,
    "sqlite": DDWafSqlTokenizer.SQLITE,
}

# ORM loops repeat one or a few statements.
_MAX_SQLI_NO_MATCH = 4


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

        dialect = _DB_SYSTEM_TO_SQL_TOKENIZER.get(event.db_system, DDWafSqlTokenizer.GENERIC).value
        checked = (query, dialect)
        # Only short exact strings: the same text is then the same WAF input. Taken before the check, so that the
        # result goes to the old list if new request data replaces it meanwhile.
        no_match = get_sqli_no_match() if type(query) is str and len(query) <= DDWAF_MAX_STRING_LENGTH else None
        if no_match is not None and checked in no_match:
            count_sqli_skip()
            return

        result = call_waf_callback(
            {EXPLOIT_PREVENTION.ADDRESS.SQLI: query, EXPLOIT_PREVENTION.ADDRESS.SQLI_TYPE: dialect},
            crop_trace="on_event",
            rule_type=EXPLOIT_PREVENTION.TYPE.SQLI,
        )
        if result and _must_block(result.actions):
            raise BlockingException(get_blocked(), EXPLOIT_PREVENTION.BLOCKING, EXPLOIT_PREVENTION.TYPE.SQLI, query)
        if no_match is not None and result and result.return_code == DDWAF_RET_CODE.DDWAF_OK and not result.timeout:
            no_match.insert(0, checked)
            del no_match[_MAX_SQLI_NO_MATCH:]
