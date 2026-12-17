from collections.abc import Callable
from dataclasses import dataclass
from typing import Any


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
