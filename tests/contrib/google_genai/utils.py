from google.genai import types

from ddtrace.llmobs._integrations.google_genai import GENERATE_METADATA_PARAMS


FULL_GENERATE_CONTENT_CONFIG = types.GenerateContentConfig(
    temperature=0,
    top_p=0.95,
    top_k=20,
    candidate_count=1,
    seed=5,
    max_output_tokens=100,
    stop_sequences=["STOP!"],
    presence_penalty=0.0,
    frequency_penalty=0.0,
    system_instruction="You are a helpful assistant.",
    automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
    safety_settings=[
        types.SafetySetting(
            category="HARM_CATEGORY_HATE_SPEECH",
            threshold="BLOCK_ONLY_HIGH",
        )
    ],
)

MOCK_GENERATE_CONTENT_RESPONSE = types.GenerateContentResponse(
    candidates=[
        types.Candidate(
            content=types.Content(
                role="model", parts=[types.Part.from_text(text="The sky is blue due to rayleigh scattering")]
            )
        )
    ],
    usage_metadata=types.GenerateContentResponseUsageMetadata(
        prompt_token_count=8, candidates_token_count=9, total_token_count=17
    ),
)

MOCK_GENERATE_CONTENT_RESPONSE_WITH_REASONING = types.GenerateContentResponse(
    candidates=[
        types.Candidate(
            content=types.Content(
                role="model",
                parts=[
                    types.Part(text="Let me think about this...", thought=True),
                    types.Part.from_text(text="The sky is blue due to rayleigh scattering"),
                ],
            )
        )
    ],
    usage_metadata=types.GenerateContentResponseUsageMetadata(
        prompt_token_count=8, candidates_token_count=9, thoughts_token_count=5, total_token_count=22
    ),
)

MOCK_GENERATE_CONTENT_RESPONSE_WITH_REASONING_STREAM = [
    types.GenerateContentResponse(
        candidates=[
            types.Candidate(content=types.Content(role="model", parts=[types.Part(text="Let me think", thought=True)]))
        ],
        usage_metadata=types.GenerateContentResponseUsageMetadata(prompt_token_count=8, total_token_count=8),
    ),
    types.GenerateContentResponse(
        candidates=[
            types.Candidate(
                content=types.Content(role="model", parts=[types.Part(text=" about this...", thought=True)])
            )
        ],
        usage_metadata=types.GenerateContentResponseUsageMetadata(prompt_token_count=8, total_token_count=8),
    ),
    types.GenerateContentResponse(
        candidates=[types.Candidate(content=types.Content(role="model", parts=[types.Part.from_text(text="The sky")]))],
        usage_metadata=types.GenerateContentResponseUsageMetadata(prompt_token_count=8, total_token_count=8),
    ),
    types.GenerateContentResponse(
        candidates=[
            types.Candidate(
                content=types.Content(
                    role="model", parts=[types.Part.from_text(text=" is blue due to rayleigh scattering")]
                )
            )
        ],
        usage_metadata=types.GenerateContentResponseUsageMetadata(
            prompt_token_count=8, candidates_token_count=9, thoughts_token_count=5, total_token_count=22
        ),
    ),
]

MOCK_GENERATE_CONTENT_RESPONSE_STREAM = [
    types.GenerateContentResponse(
        candidates=[types.Candidate(content=types.Content(role="model", parts=[types.Part.from_text(text="The sky")]))],
        usage_metadata=types.GenerateContentResponseUsageMetadata(prompt_token_count=8, total_token_count=8),
    ),
    types.GenerateContentResponse(
        candidates=[
            types.Candidate(content=types.Content(role="model", parts=[types.Part.from_text(text=" is blue")]))
        ],
        usage_metadata=types.GenerateContentResponseUsageMetadata(prompt_token_count=8, total_token_count=8),
    ),
    types.GenerateContentResponse(
        candidates=[
            types.Candidate(
                content=types.Content(role="model", parts=[types.Part.from_text(text=" due to rayleigh scattering")])
            )
        ],
        usage_metadata=types.GenerateContentResponseUsageMetadata(
            prompt_token_count=8, candidates_token_count=9, total_token_count=17
        ),
    ),
]

_STREAM_TEXT_CHUNKS = MOCK_GENERATE_CONTENT_RESPONSE_STREAM[:2] + [
    types.GenerateContentResponse(
        candidates=[
            types.Candidate(
                content=types.Content(role="model", parts=[types.Part.from_text(text=" due to rayleigh scattering")])
            )
        ],
        usage_metadata=types.GenerateContentResponseUsageMetadata(prompt_token_count=8, total_token_count=8),
    ),
]
_STREAM_FINAL_USAGE = types.GenerateContentResponseUsageMetadata(
    prompt_token_count=8, candidates_token_count=9, total_token_count=17
)

# Some backends end a stream with a chunk that only carries the finish reason and usage: its content has no
# parts, or it has no candidates at all. The google-genai types allow both fields to be None.
MOCK_GENERATE_CONTENT_RESPONSE_STREAM_FINAL_CHUNK_WITHOUT_PARTS = _STREAM_TEXT_CHUNKS + [
    types.GenerateContentResponse(
        candidates=[types.Candidate(content=types.Content(role="model"), finish_reason=types.FinishReason.STOP)],
        usage_metadata=_STREAM_FINAL_USAGE,
    ),
]
MOCK_GENERATE_CONTENT_RESPONSE_STREAM_FINAL_CHUNK_WITHOUT_CANDIDATES = _STREAM_TEXT_CHUNKS + [
    types.GenerateContentResponse(usage_metadata=_STREAM_FINAL_USAGE),
]


# for testing tool calls
def get_current_weather(location: str, unit: str = "fahrenheit") -> dict[str, object]:
    """Mock weather function for tool testing."""
    return {
        "location": location,
        "temperature": 72,
        "unit": unit,
        "forecast": "Sunny with light breeze",
    }


TOOL_GENERATE_CONTENT_CONFIG = types.GenerateContentConfig(
    tools=[get_current_weather],
    automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
    temperature=0,
)

MOCK_TOOL_CALL_RESPONSE = types.GenerateContentResponse(
    candidates=[
        types.Candidate(
            content=types.Content(
                role="model",
                parts=[types.Part.from_function_call(name="get_current_weather", args={"location": "Boston"})],
            )
        )
    ],
    usage_metadata=types.GenerateContentResponseUsageMetadata(
        prompt_token_count=10, candidates_token_count=5, total_token_count=15
    ),
)

MOCK_TOOL_FINAL_RESPONSE = types.GenerateContentResponse(
    candidates=[
        types.Candidate(
            content=types.Content(
                role="model",
                parts=[
                    types.Part.from_text(
                        text=(
                            "The weather in Boston is sunny with a light breeze and the temperature is "
                            "72 degrees Fahrenheit."
                        )
                    )
                ],
            )
        )
    ],
    usage_metadata=types.GenerateContentResponseUsageMetadata(
        prompt_token_count=25, candidates_token_count=20, total_token_count=45
    ),
)

MOCK_TOOL_CALL_RESPONSE_STREAM = [
    types.GenerateContentResponse(
        candidates=[
            types.Candidate(
                content=types.Content(
                    role="model",
                    parts=[types.Part.from_function_call(name="get_current_weather", args={"location": "Boston"})],
                )
            )
        ],
        usage_metadata=types.GenerateContentResponseUsageMetadata(
            prompt_token_count=10, candidates_token_count=5, total_token_count=15
        ),
    )
]

MOCK_TOOL_FINAL_RESPONSE_STREAM = [
    types.GenerateContentResponse(
        candidates=[
            types.Candidate(
                content=types.Content(
                    role="model",
                    parts=[types.Part.from_text(text="The weather in Boston is sunny")],
                )
            )
        ],
        usage_metadata=types.GenerateContentResponseUsageMetadata(prompt_token_count=25, total_token_count=25),
    ),
    types.GenerateContentResponse(
        candidates=[
            types.Candidate(
                content=types.Content(
                    role="model",
                    parts=[types.Part.from_text(text=" with a light breeze and the temperature")],
                )
            )
        ],
        usage_metadata=types.GenerateContentResponseUsageMetadata(prompt_token_count=25, total_token_count=25),
    ),
    types.GenerateContentResponse(
        candidates=[
            types.Candidate(
                content=types.Content(
                    role="model",
                    parts=[types.Part.from_text(text=" is 72 degrees Fahrenheit.")],
                )
            )
        ],
        usage_metadata=types.GenerateContentResponseUsageMetadata(
            prompt_token_count=25, candidates_token_count=20, total_token_count=45
        ),
    ),
]

EMBED_CONTENT_CONFIG = types.EmbedContentConfig(
    output_dimensionality=10,
)

MOCK_EMBED_CONTENT_RESPONSE = types.EmbedContentResponse(
    embeddings=[
        types.ContentEmbedding(
            values=[
                0.04906727373600006,
                0.013867330737411976,
                -0.00046187109546735883,
                -0.005779101047664881,
                -0.047801949083805084,
                -0.02821936458349228,
                0.021982954815030098,
                0.0018359724199399352,
                0.037469010800123215,
                0.03066416271030903,
            ],
            statistics=types.ContentEmbeddingStatistics(truncated=False, token_count=6.0),
        ),
        types.ContentEmbedding(
            values=[
                0.025134827393812835,
                -0.008234120485931635,
                0.012458771094677758,
                0.003421857264859823,
                -0.031902847392850494,
                0.019743895834729472,
                -0.015892734820149384,
                0.009387462847392847,
                0.042834729847392847,
                -0.008374628473928475,
            ],
            statistics=types.ContentEmbeddingStatistics(truncated=False, token_count=4.0),
        ),
    ],
    metadata=types.EmbedContentMetadata(billable_character_count=16),
)


def _as_submitted(value):
    """Mirror the conversion a metadata value undergoes on its way onto the span.

    Span data is made JSON-serializable at span finish, which turns pydantic config objects such as
    SafetySetting into plain dicts. Dumping here rather than hardcoding the result keeps these
    expectations correct across the google-genai versions in the test matrix.
    """
    if isinstance(value, list):
        return [_as_submitted(v) for v in value]
    if hasattr(value, "model_dump"):
        return value.model_dump(exclude_none=True)
    return value


def get_expected_metadata():
    metadata = {}
    for param in GENERATE_METADATA_PARAMS:
        metadata[param] = _as_submitted(getattr(FULL_GENERATE_CONTENT_CONFIG, param, None))

    return metadata


def get_expected_tool_metadata():
    metadata = {}
    for param in GENERATE_METADATA_PARAMS:
        metadata[param] = _as_submitted(getattr(TOOL_GENERATE_CONTENT_CONFIG, param, None))

    return metadata
