from collections.abc import Callable
from dataclasses import dataclass
from dataclasses import field
from typing import Any
from typing import Optional
from typing import Union

from ddtrace.internal import core
from ddtrace.internal.core.events import Event
from ddtrace.internal.core.events import event_field
from ddtrace.internal.settings.integration import IntegrationConfig


@dataclass
class DatabaseOperationBaseEvent(Event):
    """Database operation data shared by integrations and the products that consume them.

    Tracing extends it with span metadata as ddtrace._trace.events.DatabaseOperationEvent.
    """

    result: Optional["DatabaseResultEvent"] = event_field(default=None)


@dataclass
class DatabaseResultEvent(Event):
    """Cursor metadata collected before the operation ends."""

    event_name = "database.result"

    context: core.ExecutionContext[DatabaseOperationBaseEvent]
    row_count: Any = None
    row_number: Any = None
    tags: dict[str, Any] = field(default_factory=dict)


@dataclass
class DatabaseQueryPrepareEvent(Event):
    """Optional query preparation after operation metadata is available."""

    event_name = "database.query.prepare"

    context: core.ExecutionContext[DatabaseOperationBaseEvent]
    args: tuple[Any, ...]
    kwargs: dict[str, Any]
    integration_config: IntegrationConfig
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


def prepend_query_comment(comment: str, query: Any) -> Any:
    """Apply a text comment without changing the driver's query representation."""
    if isinstance(query, bytes):
        return comment.encode("utf-8", errors="strict") + query
    return comment + query


@dataclass(frozen=True)
class DatabaseQueryAdapter:
    """Driver-owned query layout and comment injector, independent of its consumers."""

    position: int
    keyword: str
    inject: Callable[[str, Any], Any] = prepend_query_comment
    comment_format: str = "sql"


@dataclass
class DatabaseIntegrationConfigEvent(Event):
    """Publish a driver's query adapter to optional consumers."""

    event_name = "database.integration.configure"

    integration_config: IntegrationConfig
    adapter: DatabaseQueryAdapter
