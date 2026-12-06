import bm
import bm.utils as utils


class DbapiTraced(bm.Scenario):
    """Time a traced sqlite3 cursor execute loop (TracedCursor._trace_method)."""

    nqueries: int
    trace_fetch: bool

    def run(self):
        from ddtrace import config
        from ddtrace.contrib.internal.sqlite3.patch import patch
        from ddtrace.trace import tracer

        # Drop spans and telemetry instead of doing agent I/O in the timed region.
        utils.drop_traces(tracer)
        utils.drop_telemetry_events()

        # trace_fetch_methods selects the cursor class at connect time, the same
        # knob DD_SQLITE_TRACE_FETCH_METHODS turns for customers.
        config.sqlite.trace_fetch_methods = self.trace_fetch
        patch()

        import sqlite3

        # In-memory database: no network, no disk. Fixed literal data, no PRNG.
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, value TEXT)")
        conn.executemany("INSERT INTO items VALUES (?, ?)", [(i, "value-%d" % i) for i in range(100)])
        cur = conn.cursor()

        query = "SELECT * FROM items WHERE id = ?"
        nqueries = self.nqueries
        trace_fetch = self.trace_fetch

        def _(loops):
            for _ in range(loops):
                for i in range(nqueries):
                    cur.execute(query, (i % 100,))
                    if trace_fetch:
                        cur.fetchall()

        yield _
