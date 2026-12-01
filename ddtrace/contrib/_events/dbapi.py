"""Compatibility imports for database event contracts."""

from ddtrace._trace.events import DatabaseOperationEvent as DatabaseOperationEvent
from ddtrace._trace.events import DatabaseResultEvent as DatabaseResultEvent
from ddtrace.internal.database import DatabaseQueryPrepareEvent as DatabaseQueryPrepareEvent
from ddtrace.internal.database import DbQueryEvent as DbQueryEvent
