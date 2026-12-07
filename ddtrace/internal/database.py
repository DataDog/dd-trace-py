from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from typing import Optional
from typing import Union

from ddtrace.internal import core
from ddtrace.internal.core.events import Event


@dataclass
class DatabaseQueryPrepareEvent(Event):
    """Optional query preparation after operation metadata is available."""

    event_name = "database.query.prepare"

    # Holds a DatabaseOperationEvent context; typed loosely because internal code cannot import tracing events.
    context: core.ExecutionContext[Any]
    args: tuple[Any, ...]
    kwargs: dict[str, Any]
    supports_query_rewriting: bool = True


@dataclass
class DbQueryEvent(Event):
    """A database query shared by instrumentation and product subscribers."""

    event_name = "db.query"

    query: Union[str, bytes, bytearray, memoryview]
    db_system: str
    # Returns the connection encoding of byte queries. It reads the live connection, so subscribers call it during
    # dispatch, and only when they need it since the lookup has a cost and can fail.
    get_encoding: Optional[Callable[[], Optional[str]]] = None
