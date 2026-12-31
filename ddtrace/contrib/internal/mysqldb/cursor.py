from ddtrace.contrib.dbapi import ConnectionEncodingMixin
from ddtrace.contrib.dbapi import FetchTracedCursor
from ddtrace.contrib.dbapi import TracedCursor


class MySQLdbTracedCursor(ConnectionEncodingMixin, TracedCursor):
    pass


class MySQLdbFetchTracedCursor(MySQLdbTracedCursor, FetchTracedCursor):
    pass
