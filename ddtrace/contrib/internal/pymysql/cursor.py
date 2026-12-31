from ddtrace.contrib.dbapi import ConnectionEncodingMixin
from ddtrace.contrib.dbapi import FetchTracedCursor
from ddtrace.contrib.dbapi import TracedCursor


class PyMySQLTracedCursor(ConnectionEncodingMixin, TracedCursor):
    pass


class PyMySQLFetchTracedCursor(PyMySQLTracedCursor, FetchTracedCursor):
    pass
