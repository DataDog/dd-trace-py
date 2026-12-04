"""A small Flask service backed by sqlite and a Redis-compatible cache, for the request workloads.

Each request runs a configurable number of SQL queries and cache commands, so a traced request
produces a Flask request span with that many child sqlite.query and redis.command spans. The cache
is fakeredis: the redis integration traces it like a real Redis client, without a server. A request
can also raise an exception from deep in a call stack.

Requests go to /items/<n> (one templated route), or, with distinct_routes above 1, to that many
literal routes /r<i>, so the request spans' resources are that many distinct strings.

The app never imports ddtrace. The worker loads it after patching flask, sqlite3 and redis, and
passes on_request, a hook for the tracer-specific work (custom tags, span links, manual spans), so
the untraced baseline runs exactly the same application code.
"""

from __future__ import annotations

import random
import sqlite3
import string
from typing import Any
from typing import Callable
from typing import Optional


ALPHABET = string.ascii_lowercase + string.digits
TABLE_ROWS = 1000
CACHE_KEYS = 64


def _text(rng: random.Random, length: int) -> str:
    return "".join(rng.choice(ALPHABET) for _ in range(max(length, 0)))


def statements(rng: random.Random, count: int, length: int) -> list[str]:
    """count distinct parameterized SELECTs, each padded with literals to about length characters."""
    base = "SELECT id, name, value FROM items WHERE id = ?"
    out = []
    for i in range(count):
        sql = f"{base} AND name <> 'q{i}'"
        while len(sql) < length:
            sql += f" AND name <> '{_text(rng, 8)}'"
        out.append(sql)
    return out


def route(spec: dict[str, Any], n: int) -> str:
    """The URL of the n-th request."""
    if spec["distinct_routes"] == 1:
        return f"/items/{n}"
    return f"/r{n % spec['distinct_routes']}"


def _raise_at(depth: int) -> None:
    if depth <= 1:
        raise ValueError("perf-explorer workload error")
    _raise_at(depth - 1)


def create_app(spec: dict[str, Any], on_request: Optional[Callable[[int], None]] = None) -> Any:
    import fakeredis
    import flask

    rng = random.Random(spec["seed"])  # nosec B311 - seeded workload, not security
    db = sqlite3.connect(":memory:", check_same_thread=False)
    db.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, name TEXT, value TEXT)")
    db.executemany(
        "INSERT INTO items (name, value) VALUES (?, ?)", [(_text(rng, 8), _text(rng, 16)) for _ in range(TABLE_ROWS)]
    )
    sql = statements(rng, spec["distinct_queries"], spec["query_length"]) if spec["db_queries"] else []
    cache = fakeredis.FakeRedis()
    keys = [f"k{i}:" + _text(rng, spec["cache_key_length"] - len(f"k{i}:")) for i in range(CACHE_KEYS)]
    value = _text(rng, spec["cache_value_length"])

    app = flask.Flask("perf_explorer_app")

    def item(n: int) -> str:
        if on_request is not None:
            on_request(n)
        for q in range(spec["db_queries"]):
            statement = sql[(n * spec["db_queries"] + q) % len(sql)]
            db.execute(statement, ((n + q) % TABLE_ROWS + 1,)).fetchall()
        for c in range(spec["cache_calls"]):
            key = keys[(n + c) % CACHE_KEYS]
            if c % 2 == 0:
                cache.set(key, value)
            else:
                cache.get(key)
        if spec["error"]:
            _raise_at(spec["error_depth"])
        return "ok"

    # Registered without the decorator: flask is not installed where the explorer is type-checked.
    if spec["distinct_routes"] == 1:
        app.add_url_rule("/items/<int:n>", view_func=item)
    else:
        for i in range(spec["distinct_routes"]):
            app.add_url_rule(f"/r{i}", endpoint=f"r{i}", view_func=lambda i=i: item(i))
    return app
