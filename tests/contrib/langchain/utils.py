from uuid import UUID

from langchain_core.messages.ai import AIMessage
from langchain_core.outputs.chat_generation import ChatGeneration
from langchain_core.outputs.chat_result import ChatResult
from langchain_core.outputs.generation import Generation
from langchain_core.outputs.llm_result import LLMResult
from langchain_core.outputs.run_info import RunInfo
from langchain_core.tools import StructuredTool


# The recorded cassettes contain these exact tool descriptions. A docstring can't be used: Python 3.13+
# strips docstring indentation at compile time, which would no longer match them.
ADD_TOOL_DESCRIPTION = "Adds a and b.\n\n        Args:\n            a: first int\n            b: second int\n        "
ADD_TOOL_DESCRIPTION_NO_BLANK = (
    "Adds a and b.\n        Args:\n            a: first int\n            b: second int\n        "
)


def add_tool(description=ADD_TOOL_DESCRIPTION):
    def add(a: int, b: int) -> int:
        return a + b

    return StructuredTool.from_function(add, description=description)


mock_langchain_llm_generate_response = LLMResult(
    generations=[
        [
            Generation(
                text="The capital of France is Paris.", generation_info={"finish_reason": "length", "logprobs": None}
            )
        ]
    ],
    llm_output={
        "token_usage": {"completion_tokens": 5, "total_tokens": 10, "prompt_tokens": 5},
        "model_name": "gpt-3.5-turbo-instruct",
    },
    run=[RunInfo(run_id=UUID("2f5f3cb3-e2aa-4092-b1e6-9ae1f1b2794b"))],
)
mock_langchain_chat_generate_response = ChatResult(
    generations=[
        ChatGeneration(
            generation_info={"finish_reason": "stop", "logprobs": None},
            message=AIMessage(
                content="The capital of France is Paris.",
                additional_kwargs={},
                response_metadata={
                    "token_usage": {"completion_tokens": 7, "prompt_tokens": 14, "total_tokens": 21},
                    "model_name": "gpt-3.5-turbo-0125",
                    "finish_reason": "stop",
                },
            ),
            text="The capital of France is Paris.",
        )
    ],
    llm_output={
        "token_usage": {"completion_tokens": 7, "prompt_tokens": 14, "total_tokens": 21},
        "model_name": "gpt-3.5-turbo-0125",
    },
)
