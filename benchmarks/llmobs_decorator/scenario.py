"""Microbenchmark for the LLMObs decorator per-call overhead.

Entry point: calling a ``@workflow``-decorated function with LLMObs enabled,
which is what every LLMObs SDK customer runs on each decorated call. The
chain, read in the source:

    customer call
      -> ddtrace/llmobs/decorators.py:_llmobs_decorator(...).inner.wrapper
      -> LLMObs.workflow (ddtrace/llmobs/_llmobs.py) -> tracer span start
      -> core "trace.span_finish" -> LLMObs._on_span_finish -> LLMObsProcessor

The measured mechanism is the wrapper's argument handling: it resolves
``inspect.signature(func)`` and calls ``bind_partial`` on the call arguments.
Before the fix that ran on every decorated call, whether or not automatic I/O
annotation was on; the fix memoizes the signature per decorated function and
skips both calls entirely when automatic I/O annotation is off.
"""

from collections.abc import Generator
from typing import Callable

import bm
import bm.utils as utils


class LLMObsDecorator(bm.Scenario):  # type: ignore[misc]
    """Per-call cost of one decorated workflow function call with LLMObs enabled."""

    automatic_io_annotation: bool

    cprofile_loops: int = 200

    def run(self) -> Generator[Callable[[int], None], None]:
        from ddtrace.llmobs import LLMObs
        from ddtrace.llmobs.decorators import workflow
        from ddtrace.trace import tracer

        # Agent proxy mode against no agent: LLMObs spans ride the APM trace, which is
        # dropped below, so the benchmark never sends anything to an intake.
        LLMObs.enable(agent_service="bench-ml-app", agentless_enabled=False, integrations_enabled=False)

        # enable() recreates the tracer writer, so drop traces afterwards. The LLMObs
        # writer buffers stay empty in this mode; _flush_batch is disabled as a guard so
        # no background flush can attempt network I/O during timing.
        utils.drop_traces(tracer)
        utils.drop_telemetry_events()
        llmobs = LLMObs._instance
        llmobs._llmobs_span_writer._flush_batch = lambda *args, **kwargs: None
        llmobs._llmobs_eval_metric_writer._flush_batch = lambda *args, **kwargs: None

        # A no-op-ish function with the argument shape of a typical decorated workflow:
        # a prompt string plus a numeric option. Annotation on covers the default
        # decorator (inputs and output annotated); annotation off covers the
        # _automatic_io_annotation=False opt-out.
        @workflow(name="bench_workflow", _automatic_io_annotation=self.automatic_io_annotation)
        def traced_workflow(prompt: str, temperature: float = 0.7) -> str:
            return "ok"

        # Warm every per-call cache before timing (the memoized signature on the fixed
        # revision, span and event internals on both sides): the scenario measures
        # steady-state calls, not first use.
        traced_workflow("warmup", 0.7)

        def _(loops: int) -> None:
            for _ in range(loops):
                traced_workflow("hello world", 0.7)

        try:
            yield _
        finally:
            LLMObs.disable()
