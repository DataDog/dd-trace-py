from dataclasses import dataclass
import json
import threading

from pydantic import BaseModel
import pytest

from ddtrace.internal.utils.formats import format_trace_id
from ddtrace.llmobs import _utils as llmobs_utils
from ddtrace.llmobs._constants import LLMOBS_STRUCT
from ddtrace.llmobs._utils import _MAX_NESTED_META_DEPTH
from ddtrace.llmobs._utils import _MAX_TRACKED_TOOL_CALLS
from ddtrace.llmobs._utils import LinkTracker
from ddtrace.llmobs._utils import _annotate_llmobs_span_data
from ddtrace.llmobs._utils import _normalize_wire_trace_id_to_hex
from ddtrace.llmobs._utils import _sanitize_metric_key
from ddtrace.llmobs._utils import _sanitize_span_event_data
from ddtrace.llmobs._utils import _trace_id_to_wire
from ddtrace.llmobs._utils import get_llmobs_span_links
from ddtrace.llmobs._utils import load_data_value
from ddtrace.llmobs._utils import safe_json
from ddtrace.llmobs.utils import Documents
from ddtrace.llmobs.utils import Messages


def test_messages_with_string():
    messages = Messages("hello")
    assert messages.messages == [{"content": "hello"}]


def test_messages_with_dict():
    messages = Messages({"content": "hello", "role": "user"})
    assert messages.messages == [{"content": "hello", "role": "user"}]


def test_messages_with_list_of_dicts():
    messages = Messages([{"content": "hello", "role": "user"}, {"content": "world", "role": "system"}])
    assert messages.messages == [{"content": "hello", "role": "user"}, {"content": "world", "role": "system"}]


def test_messages_with_incorrect_type():
    with pytest.raises(TypeError):
        Messages(123)
    with pytest.raises(TypeError):
        Messages(object())
    with pytest.raises(TypeError):
        Messages(None)


def test_messages_with_non_string_content():
    with pytest.raises(TypeError):
        Messages([{"content": 123}])
    with pytest.raises(TypeError):
        Messages([{"content": object()}])
    with pytest.raises(TypeError):
        Messages([{"content": None}])
    with pytest.raises(TypeError):
        Messages({"content": {"key": "value"}})


def test_messages_with_non_string_role():
    with pytest.raises(TypeError):
        Messages([{"content": "hello", "role": 123}])
    with pytest.raises(TypeError):
        Messages([{"content": "hello", "role": object()}])
    with pytest.raises(TypeError):
        Messages({"content": "hello", "role": {"key": "value"}})


def test_messages_with_no_role_is_ok():
    """Test that a message with no role is ok and returns a message with only content."""
    messages = Messages([{"content": "hello"}, {"content": "world"}])
    assert messages.messages == [{"content": "hello"}, {"content": "world"}]


def test_messages_with_tool_calls():
    """Test that messages can include tool calls."""
    messages = Messages(
        [
            {
                "content": "I'll help you with that calculation.",
                "role": "assistant",
                "tool_calls": [
                    {
                        "name": "calculator",
                        "arguments": {"operation": "add", "a": 5, "b": 3},
                        "tool_id": "call_123",
                        "type": "function",
                    }
                ],
            }
        ]
    )
    expected = [
        {
            "content": "I'll help you with that calculation.",
            "role": "assistant",
            "tool_calls": [
                {
                    "name": "calculator",
                    "arguments": {"operation": "add", "a": 5, "b": 3},
                    "tool_id": "call_123",
                    "type": "function",
                }
            ],
        }
    ]
    assert messages.messages == expected


def test_messages_with_tool_results():
    """Test that messages can include tool results."""
    messages = Messages(
        [
            {
                "content": "",
                "role": "tool",
                "tool_results": [
                    {"name": "calculator", "result": "8", "tool_id": "call_123", "type": "function_result"}
                ],
            }
        ]
    )
    expected = [
        {
            "content": "",
            "role": "tool",
            "tool_results": [{"name": "calculator", "result": "8", "tool_id": "call_123", "type": "function_result"}],
        }
    ]
    assert messages.messages == expected


def test_messages_with_tool_calls_minimal():
    """Test tool calls with only required fields."""
    messages = Messages(
        [
            {
                "content": "Using calculator",
                "role": "assistant",
                "tool_calls": [{"name": "calculator", "arguments": {"x": 10}}],
            }
        ]
    )
    expected = [
        {
            "content": "Using calculator",
            "role": "assistant",
            "tool_calls": [{"name": "calculator", "arguments": {"x": 10}}],
        }
    ]
    assert messages.messages == expected


def test_messages_with_tool_results_minimal():
    """Test tool results with only required fields."""
    messages = Messages([{"content": "", "role": "tool", "tool_results": [{"result": "Success"}]}])
    expected = [{"content": "", "role": "tool", "tool_results": [{"result": "Success"}]}]
    assert messages.messages == expected


def test_messages_with_both_tool_calls_and_results():
    """Test that a message can have both tool calls and tool results"""
    messages = Messages(
        [
            {
                "content": "Processing...",
                "role": "assistant",
                "tool_calls": [{"name": "calculator", "arguments": {"x": 5}}],
                "tool_results": [{"result": "10"}],
            }
        ]
    )
    expected = [
        {
            "content": "Processing...",
            "role": "assistant",
            "tool_calls": [{"name": "calculator", "arguments": {"x": 5}}],
            "tool_results": [{"result": "10"}],
        }
    ]
    assert messages.messages == expected


def test_messages_tool_calls_missing_required_fields():
    """Test that tool_calls raise errors when required fields are missing."""
    # Missing name field
    with pytest.raises(TypeError, match="ToolCall name must be a non-empty string"):
        Messages([{"content": "test", "tool_calls": [{"arguments": {"x": 5}}]}])

    # Missing arguments field
    with pytest.raises(TypeError, match="ToolCall arguments must be a dictionary"):
        Messages([{"content": "test", "tool_calls": [{"name": "calculator"}]}])

    # Empty name field
    with pytest.raises(TypeError, match="ToolCall name must be a non-empty string"):
        Messages([{"content": "test", "tool_calls": [{"name": "", "arguments": {"x": 5}}]}])

    # Invalid arguments type
    with pytest.raises(TypeError, match="ToolCall arguments must be a dictionary"):
        Messages([{"content": "test", "tool_calls": [{"name": "calculator", "arguments": "invalid"}]}])


def test_messages_tool_results_missing_required_fields():
    """Test that tool_results raise errors when required fields are missing."""
    # Missing result field
    with pytest.raises(TypeError, match="ToolResult result must be a string"):
        Messages([{"content": "test", "tool_results": [{"name": "calculator"}]}])

    # Invalid result type
    with pytest.raises(TypeError, match="ToolResult result must be a string"):
        Messages([{"content": "test", "tool_results": [{"result": 123}]}])


def test_messages_with_audio_parts():
    """Test that messages can include audio parts with inline base64 content."""
    messages = Messages(
        [
            {
                "content": "Here is the audio.",
                "role": "user",
                "audio_parts": [{"mime_type": "audio/wav", "content": "AAAA"}],
            }
        ]
    )
    expected = [
        {
            "content": "Here is the audio.",
            "role": "user",
            "audio_parts": [{"mime_type": "audio/wav", "content": "AAAA"}],
        }
    ]
    assert messages.messages == expected


def test_messages_with_audio_parts_attachment_key():
    """Test that an audio part may reference an offloaded attachment instead of inline content."""
    messages = Messages(
        [{"content": "", "role": "user", "audio_parts": [{"mime_type": "audio/mp3", "attachment_key": "abc123"}]}]
    )
    expected = [
        {"content": "", "role": "user", "audio_parts": [{"mime_type": "audio/mp3", "attachment_key": "abc123"}]}
    ]
    assert messages.messages == expected


def test_messages_audio_parts_invalid():
    """Test that audio_parts raise errors when malformed."""
    # audio_parts not a list
    with pytest.raises(TypeError, match="audio_parts must be a list"):
        Messages([{"content": "test", "audio_parts": {"mime_type": "audio/wav", "content": "AAAA"}}])

    # each audio_part must be a dict
    with pytest.raises(TypeError, match="Each audio_part must be a dictionary"):
        Messages([{"content": "test", "audio_parts": ["not-a-dict"]}])

    # missing mime_type
    with pytest.raises(TypeError, match="AudioPart mime_type must be a non-empty string"):
        Messages([{"content": "test", "audio_parts": [{"content": "AAAA"}]}])

    # neither content nor attachment_key
    with pytest.raises(TypeError, match="AudioPart must have either 'content' or 'attachment_key'"):
        Messages([{"content": "test", "audio_parts": [{"mime_type": "audio/wav"}]}])

    # both content and attachment_key (backend expects exactly one)
    with pytest.raises(TypeError, match="AudioPart must have only one of 'content' or 'attachment_key', not both"):
        Messages(
            [{"content": "test", "audio_parts": [{"mime_type": "audio/wav", "content": "AAAA", "attachment_key": "k"}]}]
        )

    # invalid content type
    with pytest.raises(TypeError, match="AudioPart content must be a base64-encoded string"):
        Messages([{"content": "test", "audio_parts": [{"mime_type": "audio/wav", "content": 123}]}])


def test_messages_with_image_parts():
    """Test that messages can include image parts with inline base64 content."""
    messages = Messages(
        [
            {
                "content": "Here is the image.",
                "role": "user",
                "image_parts": [{"mime_type": "image/png", "content": "AAAA"}],
            }
        ]
    )
    expected = [
        {
            "content": "Here is the image.",
            "role": "user",
            "image_parts": [{"mime_type": "image/png", "content": "AAAA"}],
        }
    ]
    assert messages.messages == expected


def test_messages_with_image_parts_attachment_key():
    """Test that an image part may reference an offloaded attachment instead of inline content."""
    messages = Messages(
        [{"content": "", "role": "user", "image_parts": [{"mime_type": "image/jpeg", "attachment_key": "abc123"}]}]
    )
    expected = [
        {"content": "", "role": "user", "image_parts": [{"mime_type": "image/jpeg", "attachment_key": "abc123"}]}
    ]
    assert messages.messages == expected


def test_messages_image_parts_invalid():
    """Test that image_parts raise errors when malformed."""
    # image_parts not a list
    with pytest.raises(TypeError, match="image_parts must be a list"):
        Messages([{"content": "test", "image_parts": {"mime_type": "image/png", "content": "AAAA"}}])

    # each image_part must be a dict
    with pytest.raises(TypeError, match="Each image_part must be a dictionary"):
        Messages([{"content": "test", "image_parts": ["not-a-dict"]}])

    # missing mime_type
    with pytest.raises(TypeError, match="ImagePart mime_type must be a non-empty string"):
        Messages([{"content": "test", "image_parts": [{"content": "AAAA"}]}])

    # neither content nor attachment_key
    with pytest.raises(TypeError, match="ImagePart must have either 'content' or 'attachment_key'"):
        Messages([{"content": "test", "image_parts": [{"mime_type": "image/png"}]}])

    # both content and attachment_key (backend expects exactly one)
    with pytest.raises(TypeError, match="ImagePart must have only one of 'content' or 'attachment_key', not both"):
        Messages(
            [{"content": "test", "image_parts": [{"mime_type": "image/png", "content": "AAAA", "attachment_key": "k"}]}]
        )

    # invalid content type
    with pytest.raises(TypeError, match="ImagePart content must be a base64-encoded string"):
        Messages([{"content": "test", "image_parts": [{"mime_type": "image/png", "content": 123}]}])


def test_documents_with_string():
    documents = Documents("hello")
    assert documents.documents == [{"text": "hello"}]


def test_documents_with_dict():
    documents = Documents({"text": "hello", "name": "doc1", "id": "123", "score": 0.5})
    assert len(documents.documents) == 1
    assert documents.documents == [{"text": "hello", "name": "doc1", "id": "123", "score": 0.5}]


def test_documents_with_list_of_dicts():
    documents = Documents([{"text": "hello", "name": "doc1", "id": "123", "score": 0.5}, {"text": "world"}])
    assert len(documents.documents) == 2
    assert documents.documents[0] == {"text": "hello", "name": "doc1", "id": "123", "score": 0.5}
    assert documents.documents[1] == {"text": "world"}


def test_documents_with_incorrect_type():
    with pytest.raises(TypeError):
        Documents(123)
    with pytest.raises(TypeError):
        Documents(object())
    with pytest.raises(TypeError):
        Documents(None)


def test_documents_dictionary_no_text_value():
    with pytest.raises(TypeError):
        Documents([{"text": None}])
    with pytest.raises(TypeError):
        Documents([{"name": "doc1", "id": "123", "score": 0.5}])


def test_documents_dictionary_with_incorrect_value_types():
    with pytest.raises(TypeError):
        Documents([{"text": 123}])
    with pytest.raises(TypeError):
        Documents([{"text": [1, 2, 3]}])
    with pytest.raises(TypeError):
        Documents([{"text": "hello", "id": 123}])
    with pytest.raises(TypeError):
        Documents({"text": "hello", "name": {"key": "value"}})
    with pytest.raises(TypeError):
        Documents([{"text": "hello", "score": "123"}])


def test_json_serialize_primitives():
    assert safe_json(123) == "123"
    assert safe_json(123.45) == "123.45"
    assert safe_json("hello world") == "hello world"
    assert safe_json(True) == "true"
    assert safe_json(None) == "null"


def test_json_serialize_list():
    assert safe_json([1, 2, 3]) == "[1, 2, 3]"
    assert safe_json(["hello", "world"]) == '["hello", "world"]'


def test_json_serialize_dict():
    assert safe_json({"name": "hello world", "age": 123}) == '{"age": 123, "name": "hello world"}'


def test_json_serialize_pydantic_model():
    class Model(BaseModel):
        name: str
        age: int

    pydantic_model = Model(name="hello world", age=123)
    encoded_model = safe_json(pydantic_model)
    assert encoded_model == '{"age": 123, "name": "hello world"}'


def test_json_serialize_pydantic_model_with_complex_field():
    class Metadata(BaseModel):
        key: str
        value: str

    class Model(BaseModel):
        name: str
        metadata: Metadata

    pydantic_model = Model(name="hello world", metadata=Metadata(key="goodbye", value="cruel world"))
    encoded_model = safe_json(pydantic_model)
    assert encoded_model == '{"metadata": {"key": "goodbye", "value": "cruel world"}, "name": "hello world"}'


def test_json_serialize_pydantic_model_in_list():
    class Model(BaseModel):
        name: str
        age: int

    result = safe_json([Model(name="alice", age=30), Model(name="bob", age=25)])
    assert result == '[{"age": 30, "name": "alice"}, {"age": 25, "name": "bob"}]'


def test_json_serialize_pydantic_model_in_tuple():
    class Model(BaseModel):
        name: str
        age: int

    result = safe_json((Model(name="alice", age=30), "hello"))
    assert result == '[{"age": 30, "name": "alice"}, "hello"]'


def test_json_serialize_pydantic_model_in_dict_value():
    class Model(BaseModel):
        name: str

    result = safe_json({"result": Model(name="alice")})
    assert result == '{"result": {"name": "alice"}}'


def test_json_serialize_class_with_repr():
    class Class:
        pass

    encoded_obj = safe_json(Class())
    assert '"<tests.llmobs.test_utils.test_json_serialize_class_with_repr.<locals>.Class object at 0x' in encoded_obj


def test_json_serialize_class_with_str():
    class Class:
        def __str__(self):
            return "Class"

    class_with_str = Class()
    encoded_obj = safe_json(class_with_str)
    assert encoded_obj == '"Class"'


def test_load_data_value_pydantic_model_with_unserializable_nested_field():
    """model_dump() without mode="json" can leave non-primitive nested field values (e.g. a raw
    SDK object) unconverted -- load_data_value must recurse into the dumped result to finish
    sanitizing them, not just return it as-is.
    """

    class RawObject:
        def __init__(self, value):
            self.value = value

        def __str__(self):
            return f"RawObject({self.value})"

    class Model(BaseModel):
        class Config:
            arbitrary_types_allowed = True

        name: str
        raw: RawObject

    result = load_data_value(Model(name="hello", raw=RawObject("world")))
    json.dumps(result)  # raises TypeError if not JSON-serializable
    assert result == {"name": "hello", "raw": "RawObject(world)"}


def test_load_data_value_dataclass_with_unserializable_nested_field():
    """asdict() only recurses into nested dataclasses/dicts/lists/tuples -- other field types are
    deep-copied as-is, so load_data_value must recurse into the dumped result to finish sanitizing
    them.
    """

    class RawObject:
        def __init__(self, value):
            self.value = value

        def __str__(self):
            return f"RawObject({self.value})"

    @dataclass
    class Model:
        name: str
        raw: RawObject

    result = load_data_value(Model(name="hello", raw=RawObject("world")))
    json.dumps(result)  # raises TypeError if not JSON-serializable
    assert result == {"name": "hello", "raw": "RawObject(world)"}


class TestAnnotateLLMObsSpanData:
    def test_populates_meta_struct(self, llmobs):
        """All annotated fields are stored in the correct nested positions."""
        messages_in = [{"role": "user", "content": "hello"}]
        messages_out = [{"role": "assistant", "content": "hi"}]
        tools = [{"name": "calc", "description": "A calculator", "parameters": {}}]
        links = [{"span_id": "abc", "trace_id": "def", "attributes": {"from": "output", "to": "input"}}]
        with llmobs.llm(name="test_span") as span:
            _annotate_llmobs_span_data(
                span,
                name="my_span",
                kind="llm",
                ml_app="test-app",
                model_name="gpt-4",
                model_provider="openai",
                session_id="sess-1",
                parent_id="parent-1",
                trace_id="12345",
                input_messages=messages_in,
                output_messages=messages_out,
                metadata={"temperature": 0.5},
                metrics={"input_tokens": 10},
                tags={"env": "prod"},
                tool_definitions=tools,
                span_links=links,
            )
            data = span._get_struct_tag(LLMOBS_STRUCT.KEY)
            assert data[LLMOBS_STRUCT.NAME] == "my_span"
            assert data[LLMOBS_STRUCT.ML_APP] == "test-app"
            assert data[LLMOBS_STRUCT.SESSION_ID] == "sess-1"
            assert data[LLMOBS_STRUCT.PARENT_ID] == "parent-1"
            assert data[LLMOBS_STRUCT.TRACE_ID] == "12345"
            assert data[LLMOBS_STRUCT.METRICS] == {"input_tokens": 10}
            assert {"env": "prod"}.items() <= data[LLMOBS_STRUCT.TAGS].items()
            assert data[LLMOBS_STRUCT.SPAN_LINKS] == links
            meta = data[LLMOBS_STRUCT.META]
            assert meta[LLMOBS_STRUCT.SPAN][LLMOBS_STRUCT.KIND] == "llm"
            assert meta[LLMOBS_STRUCT.MODEL_NAME] == "gpt-4"
            assert meta[LLMOBS_STRUCT.MODEL_PROVIDER] == "openai"
            assert meta[LLMOBS_STRUCT.INPUT][LLMOBS_STRUCT.MESSAGES] == messages_in
            assert meta[LLMOBS_STRUCT.OUTPUT][LLMOBS_STRUCT.MESSAGES] == messages_out
            assert meta[LLMOBS_STRUCT.METADATA] == {"temperature": 0.5}
            assert meta[LLMOBS_STRUCT.TOOL_DEFINITIONS] == tools

    def test_metadata_keys_are_stringified(self, llmobs):
        """Non-string metadata keys are coerced to strings (MLOB-7618)."""
        with llmobs.task(name="test_span") as span:
            _annotate_llmobs_span_data(span, metadata={42: "a", 2.5: "b", True: "c", None: "d"})
            metadata = span._get_struct_tag(LLMOBS_STRUCT.KEY)[LLMOBS_STRUCT.META][LLMOBS_STRUCT.METADATA]
            assert metadata == {"42": "a", "2.5": "b", "True": "c", "None": "d"}

    def test_tag_keys_and_values_are_stringified(self, llmobs):
        """Tags are serialized as string-to-string pairs, so both sides are coerced."""
        with llmobs.task(name="test_span") as span:
            _annotate_llmobs_span_data(span, tags={42: "a", None: 7, "obj": object.__new__(object)})
            tags = span._get_struct_tag(LLMOBS_STRUCT.KEY)[LLMOBS_STRUCT.TAGS]
            assert tags["42"] == "a"
            assert tags["None"] == "7"
            assert tags["obj"].startswith("<object object at")

    def test_metric_keys_are_stringified(self, llmobs):
        """A non-string metric key has no encodable representation, so it is coerced."""
        with llmobs.task(name="test_span") as span:
            _annotate_llmobs_span_data(span, metrics={42: 1, None: 2})
            assert span._get_struct_tag(LLMOBS_STRUCT.KEY)[LLMOBS_STRUCT.METRICS] == {"42": 1, "None": 2}

    def test_merges_metadata_metrics_tags_across_calls(self, llmobs):
        """metadata, metrics, and tags accumulate rather than overwrite across multiple annotate calls."""
        with llmobs.task(name="test_span") as span:
            _annotate_llmobs_span_data(
                span, metadata={"key1": "val1"}, metrics={"input_tokens": 10}, tags={"env": "prod"}
            )
            _annotate_llmobs_span_data(
                span, metadata={"key2": "val2"}, metrics={"output_tokens": 5}, tags={"version": "1.0"}
            )
            data = span._get_struct_tag(LLMOBS_STRUCT.KEY)
            assert data[LLMOBS_STRUCT.META][LLMOBS_STRUCT.METADATA] == {"key1": "val1", "key2": "val2"}
            assert data[LLMOBS_STRUCT.METRICS] == {"input_tokens": 10, "output_tokens": 5}
            assert {"env": "prod", "version": "1.0"}.items() <= data[LLMOBS_STRUCT.TAGS].items()

    def test_gateway_merges_into_dd_metadata(self, llmobs):
        """The gateway is merged into metadata._dd. The cost tags and the agent manifest stay there."""
        with llmobs.llm(name="test_span") as span:
            _annotate_llmobs_span_data(span, metadata={"temperature": 0.5}, cost_tags=["team"])
            _annotate_llmobs_span_data(span, agent_manifest={"name": "travel_agent"})
            _annotate_llmobs_span_data(span, gateway="litellm")
            _annotate_llmobs_span_data(span, cost_tags=["env"])
            metadata = span._get_struct_tag(LLMOBS_STRUCT.KEY)[LLMOBS_STRUCT.META][LLMOBS_STRUCT.METADATA]
            assert metadata == {
                "temperature": 0.5,
                "_dd": {"cost_tags": ["team", "env"], "agent_manifest": {"name": "travel_agent"}, "gateway": "litellm"},
            }

    @pytest.mark.parametrize("forged", ["boom", ["boom"], 1, None])
    def test_dd_metadata_that_is_not_a_dict_is_replaced(self, llmobs, forged):
        """The dedicated _dd writes replace a value that is not a dict, and do not raise."""
        with llmobs.llm(name="test_span") as span:
            _annotate_llmobs_span_data(span, metadata={"_dd": forged})
            _annotate_llmobs_span_data(span, gateway="litellm", cost_tags=["team"])
            metadata = span._get_struct_tag(LLMOBS_STRUCT.KEY)[LLMOBS_STRUCT.META][LLMOBS_STRUCT.METADATA]
            assert metadata == {"_dd": {"cost_tags": ["team"], "gateway": "litellm"}}


class TestSanitizeSpanEventData:
    """Non-string mapping keys are stringified so the msgpack meta_struct intake path
    does not drop the span (MLOB-7618).
    """

    def test_stringifies_top_level_non_string_keys(self):
        assert _sanitize_span_event_data({"metadata": {5: "a", 2.5: "b", None: "c"}}) == {
            "metadata": {"5": "a", "2.5": "b", "None": "c"}
        }
        assert _sanitize_span_event_data({"metadata": {True: "x", False: "y"}}) == {
            "metadata": {"True": "x", "False": "y"}
        }

    def test_stringifies_nested_non_string_keys(self):
        sanitized = _sanitize_span_event_data({"metadata": {"outer": {3: {"4": [{5: "v"}]}}}})
        assert sanitized == {"metadata": {"outer": {"3": {"4": [{"5": "v"}]}}}}

    def test_string_keyed_structures_pass_through_unchanged(self):
        original = {"metadata": {"temperature": 0.5, "nested": {"k": [1, 2, 3]}}}
        assert _sanitize_span_event_data(original) == original

    def test_does_not_mutate_input(self):
        original = {"metadata": {1: "a"}}
        _sanitize_span_event_data(original)
        assert original == {"metadata": {1: "a"}}  # original keys untouched

    def test_sanitizes_unserializable_leaves(self):
        """Raw objects stored by integrations are made JSON-safe at every nesting level. Left raw,
        they reach the agentless APM encoder, which has no fallback and drops the whole payload
        (MLOB-7962).
        """

        class SafetySetting:
            def __init__(self, threshold):
                self.threshold = threshold

            def __str__(self):
                return f"SafetySetting({self.threshold})"

        sanitized = _sanitize_span_event_data(
            {
                "metadata": {
                    "safety_settings": [SafetySetting("BLOCK_NONE")],
                    "nested": {"config": SafetySetting("BLOCK_LOW")},
                }
            }
        )
        json.dumps(sanitized)  # raises TypeError if any value is not JSON-serializable
        assert sanitized == {
            "metadata": {
                "safety_settings": ["SafetySetting(BLOCK_NONE)"],
                "nested": {"config": "SafetySetting(BLOCK_LOW)"},
            }
        }

    def test_preserves_structure_of_unserializable_leaves(self):
        """Pydantic models and dataclasses become dicts rather than opaque strings, so their fields
        stay queryable in the UI.
        """

        @dataclass
        class Params:
            temperature: float
            stop: tuple

        sanitized = _sanitize_span_event_data({"metadata": {"params": Params(temperature=0.5, stop=("a", "b"))}})
        json.dumps(sanitized)
        assert sanitized == {"metadata": {"params": {"temperature": 0.5, "stop": ["a", "b"]}}}

    def test_sanitized_leaf_structure_still_respects_depth_limit(self):
        """Structure recovered from a leaf is walked at the leaf's depth, so it cannot smuggle
        nesting past _MAX_NESTED_META_DEPTH.
        """

        @dataclass
        class Deep:
            payload: dict

        deep_dict = {"a": {"b": {"c": {"d": {"e": {"f": {"g": "leaf"}}}}}}}
        nested = {"l1": {"l2": {"l3": {"l4": {"l5": {"l6": {"l7": Deep(payload=deep_dict)}}}}}}}
        sanitized = _sanitize_span_event_data(nested)
        json.dumps(sanitized)  # the whole thing is still encodable

        def depth(node):
            if isinstance(node, dict):
                return 1 + max([depth(v) for v in node.values()] or [0])
            if isinstance(node, list):
                return 1 + max([depth(v) for v in node] or [0])
            return 0

        assert depth(sanitized) <= _MAX_NESTED_META_DEPTH

    def test_leaf_conversion_failure_falls_back_to_str(self):
        """A leaf whose conversion raises must not abort the sanitizer. If it escaped, the
        unsanitized struct would stay on the span and the agentless encoder would drop the whole
        trace -- the failure this sanitizer exists to prevent.
        """

        class Exploding:
            def model_dump(self, *args, **kwargs):
                raise RuntimeError("boom")

            def __str__(self):
                return "Exploding()"

        sanitized = _sanitize_span_event_data({"metadata": {"cfg": Exploding(), "ok": "kept"}})
        json.dumps(sanitized)
        assert sanitized == {"metadata": {"cfg": "Exploding()", "ok": "kept"}}

    def test_leaf_conversion_recursion_falls_back_to_str(self):
        """A self-returning model_dump() (e.g. a MagicMock) recurses until RecursionError, which is
        an ordinary Exception -- the sanitizer must absorb it rather than bail out mid-walk.
        """

        class Recursive:
            def model_dump(self, *args, **kwargs):
                return Recursive()

            def __str__(self):
                return "Recursive()"

        sanitized = _sanitize_span_event_data({"metadata": {"cfg": Recursive()}})
        json.dumps(sanitized)
        assert sanitized == {"metadata": {"cfg": "Recursive()"}}

    def test_leaf_with_failing_str_falls_back_to_type_placeholder(self):
        """Even __str__ is allowed to fail; the sanitizer still yields something encodable."""

        class Hostile:
            def model_dump(self, *args, **kwargs):
                raise RuntimeError("boom")

            def __str__(self):
                raise RuntimeError("no str either")

        sanitized = _sanitize_span_event_data({"metadata": {"cfg": Hostile()}})
        json.dumps(sanitized)
        assert sanitized == {"metadata": {"cfg": "[Unserializable object of type Hostile]"}}


class TestSanitizeMetricKey:
    """Dots in a metric key are read as nested-path separators by ingestion and drop the enclosing
    span batch, so they must be replaced -- including dots introduced by stringifying the key.
    """

    def test_plain_key_passthrough(self):
        assert _sanitize_metric_key("input_tokens") == "input_tokens"

    def test_dotted_key_is_replaced(self):
        assert _sanitize_metric_key("a.b.c") == "a_b_c"

    def test_non_string_key_is_stringified(self):
        assert _sanitize_metric_key(5) == "5"
        assert _sanitize_metric_key(None) == "None"

    def test_non_string_key_that_stringifies_to_a_dotted_key(self):
        assert _sanitize_metric_key(1.5) == "1_5"


class TestTraceIdNormalization:
    HEX_TRACE_ID = "ef017ddb6db557ea44fb6ce732fd0687"
    DECIMAL_TRACE_ID = str(int(HEX_TRACE_ID, 16))

    def test_normalize_canonical_hex_passthrough(self):
        assert _normalize_wire_trace_id_to_hex(self.HEX_TRACE_ID) == self.HEX_TRACE_ID

    def test_normalize_decimal_converts_to_hex(self):
        assert _normalize_wire_trace_id_to_hex(self.DECIMAL_TRACE_ID) == self.HEX_TRACE_ID

    def test_normalize_small_decimal_identity(self):
        # format_trace_id returns str(int) for values <= 2^64, so small ints stay decimal.
        assert _normalize_wire_trace_id_to_hex("12345") == "12345"

    def test_normalize_non_numeric_custom_id_passthrough(self, caplog):
        import logging

        caplog.set_level(logging.DEBUG, logger="ddtrace.llmobs._utils")
        assert _normalize_wire_trace_id_to_hex("custom-trace-id-abc") == "custom-trace-id-abc"
        assert any("not canonical hex or a decimal integer" in r.message for r in caplog.records)

    def test_normalize_uppercase_hex_passthrough(self):
        up = self.HEX_TRACE_ID.upper()
        assert _normalize_wire_trace_id_to_hex(up) == up

    def test_normalize_none_and_empty(self):
        assert _normalize_wire_trace_id_to_hex(None) is None
        assert _normalize_wire_trace_id_to_hex("") is None

    def test_normalize_32_digit_decimal_wire_value_not_misclassified_as_hex(self):
        # 32-digit decimals (older-SDK str(int128) output) must round-trip as decimal,
        # otherwise _trace_id_to_wire would re-parse as base-16 on the next hop.
        decimal_wire = "50000000000000000000000000000000"
        normalized = _normalize_wire_trace_id_to_hex(decimal_wire)
        assert normalized == format_trace_id(int(decimal_wire))
        assert _trace_id_to_wire(normalized) == decimal_wire

    def test_normalize_zero_padded_hex_passthrough_even_if_all_digits(self):
        # Leading "0" disambiguates as hex: str(int) can't emit leading zeros.
        padded_hex_all_digits = "00000000000000001234567890123456"
        assert _normalize_wire_trace_id_to_hex(padded_hex_all_digits) == padded_hex_all_digits

    def test_wire_hex_to_decimal(self):
        assert _trace_id_to_wire(self.HEX_TRACE_ID) == self.DECIMAL_TRACE_ID

    def test_wire_decimal_passthrough(self):
        assert _trace_id_to_wire(self.DECIMAL_TRACE_ID) == self.DECIMAL_TRACE_ID

    def test_wire_custom_passthrough(self):
        assert _trace_id_to_wire("custom-trace-id-abc") == "custom-trace-id-abc"

    def test_wire_none_and_empty(self):
        assert _trace_id_to_wire(None) is None
        assert _trace_id_to_wire("") is None

    def test_normalize_after_wire_recovers_hex(self):
        wire = _trace_id_to_wire(self.HEX_TRACE_ID)
        assert _normalize_wire_trace_id_to_hex(wire) == self.HEX_TRACE_ID


def _llm_span_context(i):
    return {"span_id": str(i), "trace_id": format_trace_id(i)}


def test_link_tracker_bounds_tool_calls_never_executed():
    """Tool choices that are never executed nor fed back to an LLM must not accumulate forever."""
    tracker = LinkTracker()
    total = _MAX_TRACKED_TOOL_CALLS + 10
    for i in range(total):
        tracker.on_llm_tool_choice(f"call_{i}", "extract", f'{{"i":{i}}}', _llm_span_context(i))

    assert len(tracker._tool_calls) == _MAX_TRACKED_TOOL_CALLS
    assert len(tracker._lookup_tool_id) == _MAX_TRACKED_TOOL_CALLS
    # Oldest entries are evicted first, newest are kept.
    assert "call_0" not in tracker._tool_calls
    assert ("extract", '{"i":0}') not in tracker._lookup_tool_id
    assert f"call_{total - 1}" in tracker._tool_calls
    assert tracker._lookup_tool_id[("extract", f'{{"i":{total - 1}}}')] == f"call_{total - 1}"


def test_link_tracker_bounds_tool_calls_executed_but_never_fed_back(tracer):
    tracker = LinkTracker()
    for i in range(_MAX_TRACKED_TOOL_CALLS + 10):
        args = f'{{"i":{i}}}'
        tracker.on_llm_tool_choice(f"call_{i}", "extract", args, _llm_span_context(i))
        with tracer.trace("tool") as tool_span:
            tracker.on_tool_call("extract", args, "function", tool_span)

    assert len(tracker._tool_calls) == _MAX_TRACKED_TOOL_CALLS
    assert len(tracker._lookup_tool_id) == 0


def test_link_tracker_bounds_lookup_when_tool_id_is_reused():
    tracker = LinkTracker()
    for i in range(_MAX_TRACKED_TOOL_CALLS + 10):
        tracker.on_llm_tool_choice("call_reused", "extract", f'{{"i":{i}}}', _llm_span_context(i))

    last_args = f'{{"i":{_MAX_TRACKED_TOOL_CALLS + 9}}}'
    assert list(tracker._tool_calls) == ["call_reused"]
    assert tracker._tool_calls["call_reused"].arguments == last_args
    assert tracker._lookup_tool_id == {("extract", last_args): "call_reused"}


def test_link_tracker_reregistered_tool_id_is_not_evicted_first():
    tracker = LinkTracker()
    for i in range(_MAX_TRACKED_TOOL_CALLS):
        tracker.on_llm_tool_choice(f"call_{i}", "extract", f'{{"i":{i}}}', _llm_span_context(i))
    tracker.on_llm_tool_choice("call_0", "extract", '{"i":"again"}', _llm_span_context(0))
    tracker.on_llm_tool_choice("call_new", "extract", '{"i":"new"}', _llm_span_context(1))

    assert "call_0" in tracker._tool_calls
    assert "call_1" not in tracker._tool_calls


def test_link_tracker_forgets_lookup_when_tool_output_used_without_tool_span(tracer):
    """A tool run by uninstrumented code must not block tracking the same tool call later."""
    tracker = LinkTracker()
    args = '{"q":"x"}'
    tracker.on_llm_tool_choice("call_1", "search", args, _llm_span_context(1))
    with tracer.trace("llm") as llm_span:
        tracker.on_tool_call_output_used("call_1", llm_span)
    assert tracker._tool_calls == {}
    assert tracker._lookup_tool_id == {}

    tracker.on_llm_tool_choice("call_2", "search", args, _llm_span_context(2))
    assert tracker._lookup_tool_id == {("search", args): "call_2"}
    assert "call_2" in tracker._tool_calls


def test_link_tracker_links_tool_round_trip(tracer):
    tracker = LinkTracker()
    args = '{"q":"x"}'
    tracker.on_llm_tool_choice("call_1", "search", args, _llm_span_context(1))
    with tracer.trace("tool") as tool_span:
        tracker.on_tool_call("search", args, "function", tool_span)
        tool_links = get_llmobs_span_links(tool_span)
    with tracer.trace("llm") as llm_span:
        tracker.on_tool_call_output_used("call_1", llm_span)
        llm_links = get_llmobs_span_links(llm_span)

    assert [link["span_id"] for link in tool_links] == ["1"]
    assert [link["span_id"] for link in llm_links] == [str(tool_span.span_id)]
    assert tracker._tool_calls == {}
    assert tracker._lookup_tool_id == {}


def test_link_tracker_registration_is_atomic_with_eviction():
    """Eviction from another thread must not run between storing a tool call and its lookup entry."""
    tracker = LinkTracker()
    other_thread_progressed = threading.Event()

    class _ContentionSignalingLock:
        def __init__(self, lock):
            self._lock = lock

        def __enter__(self):
            if not self._lock.acquire(blocking=False):
                other_thread_progressed.set()
                self._lock.acquire()

        def __exit__(self, *exc_info):
            self._lock.release()

    def register_newer_calls():
        for i in range(_MAX_TRACKED_TOOL_CALLS):
            tracker.on_llm_tool_choice(f"call_{i}", "extract", f'{{"i":{i}}}', _llm_span_context(i))
        other_thread_progressed.set()

    other_thread = threading.Thread(target=register_newer_calls)

    class _InterleavingLookup(dict):
        def __setitem__(self, key, value):
            if value == "call_paused" and not other_thread.is_alive():
                # Let another thread register enough calls to evict this one before its lookup is stored.
                other_thread.start()
                assert other_thread_progressed.wait(timeout=10)
            super().__setitem__(key, value)

    tracker._lock = _ContentionSignalingLock(tracker._lock)
    tracker._lookup_tool_id = _InterleavingLookup()
    tracker.on_llm_tool_choice("call_paused", "extract", '{"i":"paused"}', _llm_span_context(0))
    other_thread.join(timeout=10)

    assert not other_thread.is_alive()
    assert len(tracker._tool_calls) == _MAX_TRACKED_TOOL_CALLS
    assert len(tracker._lookup_tool_id) == _MAX_TRACKED_TOOL_CALLS
    assert all(tool_id in tracker._tool_calls for tool_id in tracker._lookup_tool_id.values())


@pytest.mark.subprocess(env={"PYTHONWARNINGS": "ignore::DeprecationWarning"})
def test_link_tracker_lock_is_reset_in_fork_child():
    """A fork taken while another thread holds the tracker lock must not deadlock the child."""
    import os

    from ddtrace.llmobs._utils import LinkTracker

    tracker = LinkTracker()
    tracker._lock.acquire()
    try:
        pid = os.fork()
        if pid == 0:
            acquired = tracker._lock.acquire(timeout=5)
            os._exit(0 if acquired else 1)
    finally:
        tracker._lock.release()
    _, status = os.waitpid(pid, 0)
    assert os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0


def test_link_tracker_tool_call_keeps_lookup_of_newer_call_with_same_arguments(tracer, monkeypatch):
    """A newer call registered with the same name and arguments while an evicted one resolves keeps its lookup."""
    monkeypatch.setattr("ddtrace.llmobs._utils._MAX_TRACKED_TOOL_CALLS", 1)
    tracker = LinkTracker()
    args = '{"q":"x"}'
    tracker.on_llm_tool_choice("call_old", "search", args, _llm_span_context(1))

    original_add_span_link = llmobs_utils.add_span_link

    def add_span_link_then_interleave(*a, **kw):
        original_add_span_link(*a, **kw)
        # Another request evicts call_old and registers a new call with the same name and arguments.
        tracker.on_llm_tool_choice("call_other", "other", "{}", _llm_span_context(2))
        tracker.on_llm_tool_choice("call_new", "search", args, _llm_span_context(3))

    monkeypatch.setattr(llmobs_utils, "add_span_link", add_span_link_then_interleave)
    with tracer.trace("tool") as tool_span:
        tracker.on_tool_call("search", args, "function", tool_span)

    assert list(tracker._tool_calls) == ["call_new"]
    assert tracker._lookup_tool_id == {("search", args): "call_new"}


def test_link_tracker_tool_call_keeps_lookup_of_newer_call_with_reused_tool_id(tracer, monkeypatch):
    """Same as above, but the newer call reuses the tool id, as ReAct ids derived from the tool name and input do."""
    monkeypatch.setattr("ddtrace.llmobs._utils._MAX_TRACKED_TOOL_CALLS", 1)
    tracker = LinkTracker()
    args = '{"q":"x"}'
    tracker.on_llm_tool_choice("call_reused", "search", args, _llm_span_context(1))

    original_add_span_link = llmobs_utils.add_span_link

    def add_span_link_then_interleave(*a, **kw):
        original_add_span_link(*a, **kw)
        # Another request evicts the call and registers an identical one under the same tool id.
        tracker.on_llm_tool_choice("call_other", "other", "{}", _llm_span_context(2))
        tracker.on_llm_tool_choice("call_reused", "search", args, _llm_span_context(3))

    monkeypatch.setattr(llmobs_utils, "add_span_link", add_span_link_then_interleave)
    with tracer.trace("tool") as tool_span:
        tracker.on_tool_call("search", args, "function", tool_span)

    assert tracker._tool_calls["call_reused"].llm_span_context == _llm_span_context(3)
    assert tracker._lookup_tool_id == {("search", args): "call_reused"}


def test_link_tracker_tool_call_resolves_lookup_and_call_together(tracer, monkeypatch):
    """An eviction between resolving the tool id and its call must not hand back a newer call under the same id."""
    monkeypatch.setattr("ddtrace.llmobs._utils._MAX_TRACKED_TOOL_CALLS", 1)
    tracker = LinkTracker()
    args = '{"q":"x"}'
    tracker.on_llm_tool_choice("call_reused", "search", args, _llm_span_context(1))

    def evict_and_reregister():
        tracker.on_llm_tool_choice("call_other", "other", "{}", _llm_span_context(2))
        tracker.on_llm_tool_choice("call_reused", "search", args, _llm_span_context(3))

    other_thread = threading.Thread(target=evict_and_reregister)
    main_thread = threading.current_thread()

    class _InterleavingLookup(dict):
        def get(self, key, default=None):
            tool_id = super().get(key, default)
            if threading.current_thread() is main_thread and other_thread.ident is None:
                # Another request evicts the call and registers an identical one right after the id is read.
                other_thread.start()
                other_thread.join(timeout=0.5)
            return tool_id

    tracker._lookup_tool_id = _InterleavingLookup(tracker._lookup_tool_id)
    with tracer.trace("tool") as tool_span:
        tracker.on_tool_call("search", args, "function", tool_span)
        tool_links = get_llmobs_span_links(tool_span)
    other_thread.join(timeout=10)

    assert not other_thread.is_alive()
    assert [link["span_id"] for link in tool_links] == ["1"]
    assert tracker._tool_calls["call_reused"].llm_span_context == _llm_span_context(3)
    assert tracker._tool_calls["call_reused"].tool_span_context is None
