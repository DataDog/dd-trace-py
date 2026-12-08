"""``LLMObs.enable(defer_span_processing=True)``: the user span processor runs on the deferred span
runner instead of in the thread that finishes the span, and the event it produces is the one the
processor would have produced there.
"""

import contextvars
import threading
import time
from typing import Optional

import pytest

from ddtrace.llmobs._constants import LLMOBS_STRUCT
from ddtrace.llmobs._constants import LLMOBS_SUBMITTED_TAG_KEY


_REQUEST: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar("request", default=None)
_SEEN: list = []


def _recording_processor(span):
    _SEEN.append((span.get_tag("name"), _REQUEST.get(), threading.get_ident()))
    if span.get_tag("drop") == "1":
        return None
    for message in span.input + span.output:
        message["content"] = message["content"].replace("secret", "[redacted]")
    span.metadata.pop("internal", None)
    return span


_DEFERRED = dict(span_processor=_recording_processor, defer_span_processing=True)


@pytest.fixture(autouse=True)
def _reset_seen():
    _SEEN.clear()
    yield
    _SEEN.clear()


def _trace(llmobs):
    """A workflow with an LLM call under a prompt, a tool and a task that fails."""
    with llmobs.workflow(name="run") as workflow:
        llmobs.annotate(workflow, input_data="question about secret", output_data="answer", tags={"name": "run"})
        with llmobs.annotation_context(prompt={"template": "Answer {q}", "variables": {"q": "it"}}):
            with llmobs.llm(model_name="m", model_provider="p", name="call") as llm:
                llmobs.annotate(
                    llm,
                    input_data=[{"role": "user", "content": "the secret is 42"}],
                    output_data=[{"role": "assistant", "content": "ok"}],
                    metadata={"temperature": 0, "internal": "x"},
                    tags={"name": "call"},
                )
        with llmobs.tool(name="lookup") as tool:
            llmobs.annotate(tool, input_data={"key": "secret"}, output_data="found", tags={"name": "lookup"})
        with pytest.raises(ValueError):
            with llmobs.task(name="fails") as task:
                llmobs.annotate(task, input_data="x", tags={"name": "fails"})
                raise ValueError("boom")


def _comparable(event):
    """The event without what differs between two runs of the same trace."""
    event = dict(event)
    for key in ("trace_id", "span_id", "parent_id", "start_ns", "duration", "_dd", "session_id"):
        event.pop(key, None)
    error = event.get("meta", {}).get("error")
    if error:
        error.pop("stack", None)
    return event


@pytest.mark.parametrize("llmobs_enable_opts", [dict(span_processor=_recording_processor)])
def test_deferred_events_equal_the_events_built_when_the_span_finishes(llmobs, llmobs_events):
    _trace(llmobs)
    llmobs.flush()
    inline = sorted((_comparable(e) for e in llmobs_events), key=lambda e: e["name"])
    assert len(inline) == 4

    llmobs_events.clear()
    llmobs._instance._defer_span_processing = True
    llmobs._instance._deferred_span_runner.start()
    _trace(llmobs)
    llmobs.flush()
    assert sorted((_comparable(e) for e in llmobs_events), key=lambda e: e["name"]) == inline


@pytest.mark.parametrize("llmobs_enable_opts", [_DEFERRED])
def test_the_processor_runs_later_in_the_context_the_span_finished_in(llmobs, llmobs_events):
    token = _REQUEST.set("request-1")
    try:
        with llmobs.llm(model_name="m", name="call") as span:
            llmobs.annotate(span, input_data="the secret", tags={"name": "call"})
    finally:
        _REQUEST.reset(token)
    assert _SEEN == []
    assert llmobs_events == []
    assert span._get_struct_tag(LLMOBS_STRUCT.KEY) is None
    assert span.get_tag(LLMOBS_SUBMITTED_TAG_KEY) == "1"

    finisher = threading.Thread(target=llmobs.flush)
    finisher.start()
    finisher.join()
    assert [seen[:2] for seen in _SEEN] == [("call", "request-1")]
    assert _SEEN[0][2] != threading.get_ident()
    assert [e["meta"]["input"]["messages"][0]["content"] for e in llmobs_events] == ["the [redacted]"]


@pytest.mark.parametrize("llmobs_enable_opts", [_DEFERRED])
def test_spans_are_processed_in_the_order_they_finished(llmobs, llmobs_events):
    _trace(llmobs)
    llmobs.flush()
    assert [name for name, _, _ in _SEEN] == ["call", "lookup", "fails", "run"]
    assert [e["name"] for e in llmobs_events] == ["call", "lookup", "fails", "run"]


@pytest.mark.parametrize("llmobs_enable_opts", [_DEFERRED])
def test_what_the_span_decides_is_read_when_it_finishes(llmobs, llmobs_events):
    _trace(llmobs)
    llmobs.flush()
    events = {e["name"]: e for e in llmobs_events}
    assert events["call"]["meta"]["input"]["prompt"]["template"] == "Answer {q}"
    assert events["call"]["meta"]["metadata"] == {"temperature": 0}
    assert events["fails"]["status"] == "error"
    assert events["fails"]["meta"]["error"]["message"] == "boom"


@pytest.mark.parametrize("llmobs_enable_opts", [_DEFERRED])
def test_a_span_the_processor_drops_sends_no_event(llmobs, llmobs_events):
    with llmobs.task(name="dropped") as span:
        llmobs.annotate(span, input_data="x", tags={"name": "dropped", "drop": "1"})
    llmobs.flush()
    assert [name for name, _, _ in _SEEN] == ["dropped"]
    assert llmobs_events == []


@pytest.mark.parametrize("llmobs_enable_opts", [_DEFERRED])
def test_disabling_finishes_what_is_waiting(llmobs, llmobs_events):
    with llmobs.task(name="last") as span:
        llmobs.annotate(span, input_data="x", tags={"name": "last"})
    llmobs.disable()
    assert [e["name"] for e in llmobs_events] == ["last"]


@pytest.mark.parametrize("llmobs_enable_opts", [_DEFERRED])
def test_the_runner_thread_finishes_spans_without_a_flush(llmobs, llmobs_events):
    with llmobs.task(name="background") as span:
        llmobs.annotate(span, input_data="x", tags={"name": "background"})
    for _ in range(300):
        if llmobs_events:
            break
        time.sleep(0.01)
    assert [e["name"] for e in llmobs_events] == ["background"]
    assert _SEEN[0][2] != threading.get_ident()
