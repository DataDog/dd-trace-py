from unittest.mock import patch

import pytest

from ddtrace.aiguard import AIGuardAbortError
from ddtrace.aiguard import Message
from ddtrace.aiguard import Options
from ddtrace.aiguard._trace_utils import _aiguard_manual_keep
from ddtrace.appsec._trace_utils import _asm_manual_keep
from ddtrace.constants import USER_KEEP
from ddtrace.internal.constants import SAMPLING_DECISION_TRACE_TAG_KEY
from ddtrace.internal.constants import TRACE_SOURCE_PROPAGATION_KEY
from ddtrace.internal.constants import SamplingMechanism
from ddtrace.propagation.http import HTTPPropagator
from tests.aiguard.utils import mock_evaluate_response
from tests.aiguard.utils import override_ai_guard_config
from tests.utils import override_global_config


MESSAGES = [
    Message(role="user", content="What is the meaning of life?"),
]

AI_GUARD_DM = "-%d" % SamplingMechanism.AI_GUARD


def _manual_keep(span):
    span._override_sampling_decision(USER_KEEP)


def _chunk_sampling_tags(chunks):
    return [
        [(s.name, s.get_tag(SAMPLING_DECISION_TRACE_TAG_KEY), s.get_tag(TRACE_SOURCE_PROPAGATION_KEY)) for s in chunk]
        for chunk in chunks
    ]


class TestAiguardManualKeep:
    """Tests for _aiguard_manual_keep and its integration with AI Guard evaluate."""

    def test_aiguard_manual_keep_sets_user_keep_priority(self, tracer):
        """_aiguard_manual_keep sets the sampling priority to USER_KEEP."""
        with tracer.trace("root_span") as span:
            _aiguard_manual_keep(span)
            assert span.context.sampling_priority == USER_KEEP

    def test_aiguard_manual_keep_sets_decision_maker_tag(self, tracer):
        """_aiguard_manual_keep sets _dd.p.dm to -13 (AI_GUARD)."""
        with tracer.trace("root_span") as span:
            _aiguard_manual_keep(span)
            assert span.get_tag(SAMPLING_DECISION_TRACE_TAG_KEY) == "-%d" % SamplingMechanism.AI_GUARD

    def test_aiguard_manual_keep_sets_trace_source_bit(self, tracer):
        """_aiguard_manual_keep sets the AI Guard bit (0x20 -> "20") on _dd.p.ts."""
        with tracer.trace("root_span") as span:
            _aiguard_manual_keep(span)
            assert span.context._meta[TRACE_SOURCE_PROPAGATION_KEY] == "20"

    def test_aiguard_and_asm_trace_source_bits_are_ored(self, tracer):
        """ASM (0x02) and AI Guard (0x20) bits accumulate into "22" regardless of order."""
        with tracer.trace("root_span") as span:
            _asm_manual_keep(span)
            _aiguard_manual_keep(span)
            assert span.context._meta[TRACE_SOURCE_PROPAGATION_KEY] == "22"

    def test_aiguard_manual_keep_sets_decision_maker_on_trace_context(self, tracer):
        """_aiguard_manual_keep sets -13 on the trace context that child spans share."""
        with tracer.trace("root_span") as root:
            with tracer.trace("ai_guard") as child:
                _aiguard_manual_keep(root)
                assert root.context._meta[SAMPLING_DECISION_TRACE_TAG_KEY] == AI_GUARD_DM
                assert child.context._meta[SAMPLING_DECISION_TRACE_TAG_KEY] == AI_GUARD_DM

    @pytest.mark.parametrize(
        "prior_keep, trace_source",
        [(None, "20"), (_manual_keep, "20"), (_asm_manual_keep, "22")],
        ids=["no_prior_keep", "manual_keep", "asm_keep"],
    )
    def test_aiguard_manual_keep_propagates_decision_maker(self, tracer, prior_keep, trace_source):
        """Datadog and W3C headers carry -13, replacing an earlier decision maker and keeping its source bit."""
        headers = {}
        with override_global_config(dict(_propagation_style_inject=["datadog", "tracecontext"])):
            with tracer.trace("root_span") as root:
                if prior_keep is not None:
                    prior_keep(root)
                with tracer.trace("ai_guard") as child:
                    _aiguard_manual_keep(root)
                    HTTPPropagator.inject(child.context, headers)

        assert headers["x-datadog-sampling-priority"] == str(USER_KEEP)
        assert {f"_dd.p.dm={AI_GUARD_DM}", f"_dd.p.ts={trace_source}"} <= set(headers["x-datadog-tags"].split(","))
        assert {f"s:{USER_KEEP}", f"t.dm:{AI_GUARD_DM}", f"t.ts:{trace_source}"} <= set(
            headers["tracestate"].removeprefix("dd=").split(";")
        )
        assert root.get_tag(SAMPLING_DECISION_TRACE_TAG_KEY) == AI_GUARD_DM

    def test_aiguard_manual_keep_tags_partially_flushed_child(self, tracer, test_spans, monkeypatch):
        """A child flushed before its root carries -13 and the ASM + AI Guard source bits."""
        monkeypatch.setattr(tracer._span_aggregator, "partial_flush_enabled", True)
        monkeypatch.setattr(tracer._span_aggregator, "partial_flush_min_spans", 1)
        with tracer.trace("root_span") as root:
            _asm_manual_keep(root)
            with tracer.trace("ai_guard"):
                _aiguard_manual_keep(root)

        assert _chunk_sampling_tags(test_spans.pop_traces()) == [
            [("ai_guard", AI_GUARD_DM, "22")],
            [("root_span", AI_GUARD_DM, "22")],
        ]

    @patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
    def test_evaluate_sets_manual_keep_on_root_span(self, mock_execute_request, tracer, test_spans):
        """After a successful evaluate, the root span should have USER_KEEP priority and AI_GUARD decision maker."""
        mock_execute_request.return_value = mock_evaluate_response("ALLOW")

        with override_ai_guard_config(
            dict(
                _ai_guard_enabled="True",
                _ai_guard_endpoint="https://api.example.com/ai-guard",
                _dd_api_key="test-api-key",
                _dd_app_key="test-app-key",
            )
        ):
            from ddtrace.aiguard import new_ai_guard_client

            client = new_ai_guard_client()
            with tracer.trace("root_span") as root_span:
                client.evaluate(MESSAGES)

        assert root_span.context.sampling_priority == USER_KEEP
        assert root_span.get_tag(SAMPLING_DECISION_TRACE_TAG_KEY) == "-%d" % SamplingMechanism.AI_GUARD

    @patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
    def test_evaluate_sets_manual_keep_on_root_span_blocking(self, mock_execute_request, tracer, test_spans):
        """After a blocking evaluate (ABORT), the root span should still have USER_KEEP and AI_GUARD decision maker."""
        mock_execute_request.return_value = mock_evaluate_response("ABORT", reason="blocked", tags=["test_tag"])

        with override_ai_guard_config(
            dict(
                _ai_guard_enabled="True",
                _ai_guard_endpoint="https://api.example.com/ai-guard",
                _dd_api_key="test-api-key",
                _dd_app_key="test-app-key",
            )
        ):
            from ddtrace.aiguard import new_ai_guard_client

            client = new_ai_guard_client()
            with tracer.trace("root_span") as root_span:
                with pytest.raises(AIGuardAbortError):
                    client.evaluate(MESSAGES, Options(block=True))

        assert root_span.context.sampling_priority == USER_KEEP
        assert root_span.get_tag(SAMPLING_DECISION_TRACE_TAG_KEY) == "-%d" % SamplingMechanism.AI_GUARD

    @patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
    def test_evaluate_sets_manual_keep_on_root_span_deny_non_blocking(self, mock_execute_request, tracer, test_spans):
        """After a non-blocking DENY evaluate, the root span should have USER_KEEP and AI_GUARD decision maker."""
        mock_execute_request.return_value = mock_evaluate_response("DENY", reason="denied", tags=["deny_tag"])

        with override_ai_guard_config(
            dict(
                _ai_guard_enabled="True",
                _ai_guard_endpoint="https://api.example.com/ai-guard",
                _dd_api_key="test-api-key",
                _dd_app_key="test-app-key",
            )
        ):
            from ddtrace.aiguard import new_ai_guard_client

            client = new_ai_guard_client()
            with tracer.trace("root_span") as root_span:
                result = client.evaluate(MESSAGES, Options(block=False))

        assert result["action"] == "DENY"
        assert root_span.context.sampling_priority == USER_KEEP
        assert root_span.get_tag(SAMPLING_DECISION_TRACE_TAG_KEY) == "-%d" % SamplingMechanism.AI_GUARD

    @patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
    def test_evaluate_no_root_span_does_not_crash(self, mock_execute_request, ai_guard_client):
        """When there is no root span, evaluate should complete without errors."""
        mock_execute_request.return_value = mock_evaluate_response("ALLOW")
        result = ai_guard_client.evaluate(MESSAGES)
        assert result["action"] == "ALLOW"

    @patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
    def test_evaluate_manual_keep_applied_to_root_not_ai_guard_span(self, mock_execute_request, tracer, test_spans):
        """The manual keep tags should be on the root span, not the AI Guard child span."""
        mock_execute_request.return_value = mock_evaluate_response("ALLOW")

        with override_ai_guard_config(
            dict(
                _ai_guard_enabled="True",
                _ai_guard_endpoint="https://api.example.com/ai-guard",
                _dd_api_key="test-api-key",
                _dd_app_key="test-app-key",
            )
        ):
            from ddtrace.aiguard import new_ai_guard_client

            client = new_ai_guard_client()
            with tracer.trace("root_span") as root_span:
                client.evaluate(MESSAGES)

        # Root span should have the manual keep tags
        assert root_span.get_tag(SAMPLING_DECISION_TRACE_TAG_KEY) == "-%d" % SamplingMechanism.AI_GUARD

        # Find the AI Guard child span and verify it does NOT have the decision maker tag
        ai_guard_span = None
        for span in test_spans.spans:
            if span.name == "ai_guard":
                ai_guard_span = span
                break
        assert ai_guard_span is not None
        assert ai_guard_span.get_tag(SAMPLING_DECISION_TRACE_TAG_KEY) is None

    @patch("ddtrace.aiguard._api_client.AIGuardClient._execute_request")
    def test_evaluate_propagates_ai_guard_decision_maker(
        self, mock_execute_request, ai_guard_client, tracer, test_spans, monkeypatch
    ):
        """After evaluate, injected headers and the ai_guard span flushed before its root carry -13."""
        mock_execute_request.return_value = mock_evaluate_response("ALLOW")
        monkeypatch.setattr(tracer._span_aggregator, "partial_flush_enabled", True)
        monkeypatch.setattr(tracer._span_aggregator, "partial_flush_min_spans", 1)
        headers = {}
        with override_global_config(dict(_propagation_style_inject=["datadog"])):
            with tracer.trace("root_span") as root_span:
                ai_guard_client.evaluate(MESSAGES)
                HTTPPropagator.inject(root_span.context, headers)

        assert headers["x-datadog-sampling-priority"] == str(USER_KEEP)
        assert {f"_dd.p.dm={AI_GUARD_DM}", "_dd.p.ts=20"} <= set(headers["x-datadog-tags"].split(","))
        assert _chunk_sampling_tags(test_spans.pop_traces()) == [
            [("ai_guard", AI_GUARD_DM, "20")],
            [("root_span", AI_GUARD_DM, "20")],
        ]
