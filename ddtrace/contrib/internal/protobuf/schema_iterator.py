from google.protobuf.descriptor import FieldDescriptor

from ddtrace.internal import core
from ddtrace.internal.core.events.schema import SchemaBuilder
from ddtrace.internal.core.events.schema import SchemaIterator
from ddtrace.internal.core.events.schema import SchemaOperationEvent

# from google._upb._message import Descriptor
from ddtrace.trace import Span


class SchemaExtractor(SchemaIterator):
    SERIALIZATION = "serialization"
    DESERIALIZATION = "deserialization"
    PROTOBUF = "protobuf"

    def __init__(self, schema):
        self.schema = schema

    @staticmethod
    def extract_property(
        field: FieldDescriptor, schema_name: str, field_name: str, builder: SchemaBuilder, depth: int
    ) -> int:
        array = False
        type_ = None
        format_ = None
        description = None
        ref = None
        enum_values = None

        type_format = SchemaExtractor.get_type_and_format(field.type)
        type_ = type_format[0]
        format_ = type_format[1]

        if type_ is None and format_ == "Message type":
            format_ = None
            ref = "#/components/schemas/" + field.message_type.name
            if not SchemaExtractor.extract_schema(field.message_type, builder, depth):
                return False
        elif format_ == "enum":
            enum_values = [value.name for value in field.enum_type.values]
        return builder.add_property(schema_name, field_name, array, type_, description, ref, format_, enum_values)

    @staticmethod
    def extract_schema(schema, builder: SchemaBuilder, depth: int) -> bool:
        depth += 1
        schema_name = schema.name
        if not builder.should_extract_schema(schema_name, depth):
            return False
        try:
            for field_name, field_desc in schema.fields_by_name.items():
                if not SchemaExtractor.extract_property(field_desc, schema_name, field_name, builder, depth):
                    return False
        except Exception:
            return False
        return True

    def iterate_over_schema(self, builder: SchemaBuilder):
        self.extract_schema(self.schema, builder, 0)

    @staticmethod
    def attach_schema_on_span(descriptor, span: Span, operation: str):
        if descriptor is None or span is None:
            return

        # Pass the schema unwalked; DSM walks it only when sampled.
        core.dispatch_event(
            SchemaOperationEvent(
                span=span,
                operation=operation,
                schema_type=SchemaExtractor.PROTOBUF,
                schema_name=descriptor.name,
                iterator=SchemaExtractor(descriptor),
            )
        )

    @staticmethod
    def get_type_and_format(type_: int) -> tuple:
        type_format_mapping = {
            1: ("number", "double"),
            2: ("number", "float"),
            3: ("integer", "int64"),
            4: ("integer", "uint64"),
            5: ("integer", "int32"),
            6: ("integer", "fixed64"),
            7: ("integer", "fixed32"),
            8: ("boolean", None),
            9: ("string", None),
            10: ("object", "Group type"),  # Group types are deprecated
            11: (None, "Message type"),  # Placeholder for handling messages
            12: ("string", "byte"),
            13: ("integer", "uint32"),
            14: ("string", "enum"),
            15: ("integer", "sfixed32"),
            16: ("integer", "sfixed64"),
            17: ("integer", "int32"),
            18: ("integer", "int64"),
        }

        # Default values for unknown types
        return type_format_mapping.get(type_, ("string", None))
