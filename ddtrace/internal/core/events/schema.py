"""Contracts for integrations that serialize messages with a schema (Avro, Protobuf).

Integrations walk their SDK's schema type; consumers decide whether and how to build a schema
from it. Without a listener a dispatch does nothing.
"""

from dataclasses import dataclass
from typing import Any
from typing import Optional
from typing import Protocol

from ddtrace.internal.core.events import Event
from ddtrace.internal.core.events import event_field


class SchemaBuilder(Protocol):
    """Receives the fields of a serialization schema as an integration walks it."""

    def should_extract_schema(self, schema_name: str, depth: int) -> bool:
        """Return whether to walk schema_name, which also marks it as visited."""
        ...

    def add_property(
        self,
        schema_name: str,
        field_name: str,
        is_array: bool,
        type_: Optional[str],
        description: Optional[str],
        ref: Optional[str],
        format_: Optional[str],
        enum_values: Optional[list[str]],
    ) -> bool:
        """Record a field of schema_name; return False once the builder accepts no more."""
        ...


class SchemaIterator(Protocol):
    """Walks one SDK-specific schema, reporting its fields to a SchemaBuilder."""

    def iterate_over_schema(self, builder: SchemaBuilder) -> None: ...


@dataclass
class SchemaOperationEvent(Event):
    """A message was serialized or deserialized with a schema while span was active.

    Consumers walk iterator only when they need the schema, so integrations hand it over
    without traversing it.
    """

    event_name = "schema.operation"

    span: Any = event_field()
    operation: str = event_field()
    schema_type: str = event_field()
    schema_name: str = event_field()
    iterator: SchemaIterator = event_field()
