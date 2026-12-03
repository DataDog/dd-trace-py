from collections.abc import AsyncGenerator
from collections.abc import Generator

import asyncpg
import pytest

from ddtrace.appsec import _asm_request_context
from ddtrace.appsec._constants import SPAN_DATA_NAMES
from ddtrace.appsec._constants import STACK_TRACE
from ddtrace.appsec._contrib.dbapi.subscribers import AppSecDbApiSubscriber
from ddtrace.contrib._events.dbapi import DbQueryEvent
from ddtrace.contrib.internal.asyncpg.patch import patch
from ddtrace.contrib.internal.asyncpg.patch import unpatch
from ddtrace.internal import core
from ddtrace.internal._exceptions import BlockingException
from tests.appsec.rules import RULES_EXPLOIT_PREVENTION_BLOCKING
from tests.appsec.utils import asm_context
from tests.appsec.utils import is_blocked
from tests.contrib.config import POSTGRES_CONFIG


@pytest.fixture(autouse=True)
def patch_asyncpg() -> Generator[None, None, None]:
    patch()
    yield
    unpatch()


@pytest.fixture
async def patched_conn() -> AsyncGenerator[asyncpg.Connection, None]:
    conn = await asyncpg.connect(
        host=POSTGRES_CONFIG["host"],
        port=POSTGRES_CONFIG["port"],
        user=POSTGRES_CONFIG["user"],
        database=POSTGRES_CONFIG["dbname"],
        password=POSTGRES_CONFIG["password"],
    )
    yield conn
    await conn.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "param,query,attack",
    [
        ("alice", "SELECT 1 WHERE 'alice' = 'alice'", False),
        ("' OR 1=1 --", "SELECT 1 WHERE 'alice' = '' OR 1=1 --'", True),
        # PostgreSQL-specific dollar-quoted string literal (verifies postgresql tokenizer selection)
        ("$$ OR 1=1 --", "SELECT 1 WHERE 'alice' = $$$$ OR 1=1 --$$", True),
    ],
)
async def test_rasp_sqli_blocking(tracer, test_spans, patched_conn, param, query, attack):
    test_spans.reset()
    with asm_context(
        tracer=tracer,
        config={
            "_asm_enabled": True,
            "_ep_enabled": True,
            "_ep_stack_trace_enabled": True,
            "_asm_static_rule_file": RULES_EXPLOIT_PREVENTION_BLOCKING,
        },
    ) as entry_span:
        _asm_request_context.set_waf_address(SPAN_DATA_NAMES.REQUEST_QUERY, {"name": param})
        _asm_request_context.call_waf_callback()
        listener = AppSecDbApiSubscriber.on_event
        core.on(DbQueryEvent.event_name, listener)
        try:
            if attack:
                with pytest.raises(BlockingException):
                    await patched_conn.fetchval(query)
            else:
                assert await patched_conn.fetchval(query) == 1
        finally:
            core.reset_listeners(DbQueryEvent.event_name, listener)

    assert is_blocked(entry_span) is attack
    if attack:
        traces = entry_span._get_struct_tag(STACK_TRACE.TAG)
        assert traces is not None
        top_frame = traces[STACK_TRACE.RASP][0]["frames"][0]
        assert "/ddtrace/" not in top_frame["file"]
        assert "/wrapt/" not in top_frame["file"]
        assert [s for s in test_spans.get_spans() if s.resource == query] == []
    else:
        assert [s for s in test_spans.get_spans() if s.resource == query]
