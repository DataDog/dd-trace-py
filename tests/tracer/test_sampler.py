import logging
from typing import Optional
from unittest import mock

import pytest

from ddtrace._trace.sampler import DatadogSampler
from ddtrace._trace.sampler import RateSampler
from ddtrace._trace.sampling_rule import SamplingRule
from ddtrace.constants import _SAMPLING_AGENT_DECISION
from ddtrace.constants import _SAMPLING_LIMIT_DECISION
from ddtrace.constants import _SAMPLING_PRIORITY_KEY
from ddtrace.constants import _SAMPLING_RULE_DECISION
from ddtrace.constants import AUTO_KEEP
from ddtrace.constants import USER_KEEP
from ddtrace.constants import USER_REJECT
from ddtrace.internal.constants import DEFAULT_SAMPLING_RATE_LIMIT
from ddtrace.internal.glob_matching import GlobMatcher
from ddtrace.internal.rate_limiter import RateLimiter
from ddtrace.internal.sampling import SAMPLING_DECISION_TRACE_TAG_KEY
from ddtrace.internal.sampling import SamplingMechanism
from ddtrace.trace import Span
from tests.utils import scoped_tracer

from ..utils import override_global_config


def assert_sampling_decision_tags(
    span: Span,
    agent: Optional[float] = None,
    limit: Optional[float] = None,
    rule: Optional[float] = None,
    sampling_priority: Optional[int] = None,
    trace_tag: Optional[str] = None,
) -> None:
    """Check supplied metric expectations, including zero; None leaves a metric unchecked."""
    metric_agent = span.get_metric(_SAMPLING_AGENT_DECISION)
    metric_limit = span.get_metric(_SAMPLING_LIMIT_DECISION)
    metric_rule = span.get_metric(_SAMPLING_RULE_DECISION)
    metric_sampling_priority = span.get_metric(_SAMPLING_PRIORITY_KEY)
    if agent is not None:
        assert metric_agent == agent
    if limit is not None:
        assert metric_limit == limit
    if rule is not None:
        assert metric_rule == rule
    if sampling_priority is not None:
        assert metric_sampling_priority == sampling_priority

    if trace_tag:
        assert span.context._meta[SAMPLING_DECISION_TRACE_TAG_KEY] == trace_tag
    else:
        assert SAMPLING_DECISION_TRACE_TAG_KEY not in span.context._meta


def create_span(name="test.span", service=""):
    with scoped_tracer() as tracer:
        span = tracer.trace(name=name, service=service)
        span.finish()
        return span


class TestRateSampler:
    def test_set_sample_rate(self):
        sampler = RateSampler()
        assert sampler.sample_rate == 1.0, "RateSampler rate should default to 1.0"

        for rate in [0.001, 0.01, 0.1, 0.25, 0.5, 0.75, 0.99999999, 1.0, 1]:
            sampler.set_sample_rate(rate)
            assert sampler.sample_rate == float(rate), "Setting the rate on a RateSampler should work"

            sampler.set_sample_rate(str(rate))
            assert sampler.sample_rate == float(rate), "The rate can be set as a string"

    def test_deterministic_behavior(self, tracer, test_spans):
        """Test that for a given trace ID, the result is always the same"""
        # Since RateSampler does not set the sampling priority on a span, we will use a DatadogSampler
        # with rate limiting disabled.
        tracer._sampler = DatadogSampler(rules=[SamplingRule(sample_rate=0.75)], rate_limit=-1)

        for i in range(10):
            span = tracer.trace(str(i))
            span.finish()

            samples = test_spans.pop()
            assert len(samples) == 1, (
                f"Tracer should always store a single span, regardless of sampling decision {samples}"
            )
            sampled = len(samples) == 1 and samples[0].context.sampling_priority > 0
            for _ in range(10):
                other_span = Span(str(i), trace_id=span.trace_id)
                assert sampled == tracer._sampler.sample(other_span), (
                    "sampling should give the same result for a given trace_id"
                )

    def test_deterministic_behavior_with_list_of_trace_ids(self):
        """Test that specific trace IDs are consistently kept or dropped"""
        sample_rate = 0.5
        rule = SamplingRule(sample_rate=sample_rate)
        rate = RateSampler(sample_rate=sample_rate)

        test_cases = [
            (6645412625895797507, False),
            (8696342848850656916, True),
            (14629469446186818297, False),
            (13794769880582338323, True),
            (18444899399302180861, False),
            (18446744073709551615, False),
            (10, False),
        ]

        for trace_id, expected_decision in test_cases:
            span = Span(name="test.span", trace_id=trace_id)

            for _ in range(10):
                rule_sample_decision = rule.sample(span)
                rate_sample_decision = rate.sample(span._trace_id_64bits)
                assert rule_sample_decision == rate_sample_decision == expected_decision, (
                    f"Trace ID {trace_id} should be {'kept' if expected_decision else 'dropped'} "
                    f"with sample rate {sample_rate}, but got SamplingRule:{rule_sample_decision} "
                    f"and RateSampler:{rate_sample_decision}"
                )

    def test_negative_sample_rate_raises_error(self, tracer):
        tracer._sampler = RateSampler(sample_rate=-0.5)
        assert tracer._sampler.sample_rate == 0

    def test_sample_rate_0_does_not_reset_to_1(self, tracer):
        tracer._sampler = RateSampler(sample_rate=0)
        assert tracer._sampler.sample_rate == 0, (
            "Setting the sample rate to zero should result in the sample rate being zero"
        )


# RateByServiceSamplerTest Cases
def test_default_key():
    assert "service:,env:" == DatadogSampler._default_key, "default key should correspond to no service and no env"


def test_key():
    assert DatadogSampler._default_key == DatadogSampler._key(None, None), (
        "_key() with None arguments returns the default key"
    )
    assert "service:mcnulty,env:" == DatadogSampler._key(service="mcnulty", env=None), (
        "_key call with service name returns expected result"
    )
    assert "service:,env:test" == DatadogSampler._key(None, env="test"), (
        "_key call with env name returns expected result"
    )
    assert "service:mcnulty,env:test" == DatadogSampler._key(service="mcnulty", env="test"), (
        "_key call with service and env name returns expected result"
    )
    assert "service:mcnulty,env:test" == DatadogSampler._key("mcnulty", "test"), (
        "_key call with service and env name as positional args returns expected result"
    )


@pytest.mark.parametrize(
    "sample_rate,expectation",
    [
        (0.0, True),
        (1.0, True),
        (0.000001, True),
        (0.999999, True),
        (-0.000000001, 0),
        (1.0000000001, 1),
    ]
    + [(1 / i, True) for i in range(1, 50)]
    + [(-(1 / i), 0) for i in range(1, 50)]
    + [(1 + (1 / i), 1) for i in range(1, 50)],
)
def test_sampling_rule_init_sample_rate(sample_rate, expectation):
    rule = SamplingRule(sample_rate=sample_rate)
    assert rule.sample_rate == (sample_rate if expectation is True else expectation), (
        "SamplingRule should store the rate it's initialized with"
    )


def test_sampling_rule_init_defaults():
    rule = SamplingRule(sample_rate=1.0)
    assert rule.sample_rate == 1.0, "SamplingRule rate should default to 1"
    assert rule.service is None, "SamplingRule service should default to none"
    assert rule.name is None, "SamplingRule name should default to none"


def test_sampling_rule_init():
    a_regex = "*request"
    a_string = "my-service"

    rule = SamplingRule(
        sample_rate=0.0,
        service=a_string,
        name=a_regex,
    )

    assert rule.sample_rate == 0.0, "SamplingRule should store the rate it's initialized with"
    assert rule.service.pattern == a_string, "SamplingRule should store the service it's initialized with"
    assert rule.name.pattern == a_regex, "SamplingRule should store the name regex it's initialized with"


def test_sampling_rule_init_discard_default():
    rule = SamplingRule(sample_rate=1.0)
    assert rule.discard is False, "SamplingRule discard should default to False"


def test_sampling_rule_init_discard():
    rule = SamplingRule(sample_rate=0.0, discard=True)
    assert rule.discard is True
    assert "discard=True" in repr(rule)


def test_sampling_rule_eq_discard():
    assert SamplingRule(sample_rate=1.0, discard=True) == SamplingRule(sample_rate=1.0, discard=True)
    assert SamplingRule(sample_rate=1.0, discard=True) != SamplingRule(sample_rate=1.0, discard=False)


@pytest.mark.parametrize(
    "rule_1,rule_2,expected_to_be_equal",
    [
        (SamplingRule(sample_rate=1.0), SamplingRule(sample_rate=1.0), True),
        (SamplingRule(sample_rate=0.5), SamplingRule(sample_rate=0.5), True),
        (SamplingRule(sample_rate=0.0), SamplingRule(sample_rate=0.0), True),
        (SamplingRule(sample_rate=0.5), SamplingRule(sample_rate=1.0), False),
        (SamplingRule(sample_rate=1.0, service="my-svc"), SamplingRule(sample_rate=1.0, service="my-svc"), True),
        (SamplingRule(sample_rate=1.0, service="my-svc"), SamplingRule(sample_rate=1.0, service="other-svc"), False),
        (SamplingRule(sample_rate=1.0, service="my-svc"), SamplingRule(sample_rate=0.5, service="my-svc"), False),
        (
            SamplingRule(sample_rate=1.0, name="span.name"),
            SamplingRule(sample_rate=1.0, name="span.name"),
            True,
        ),
        (
            SamplingRule(sample_rate=1.0, name="span.name"),
            SamplingRule(sample_rate=0.5, name="span.name"),
            False,
        ),
        (SamplingRule(sample_rate=1.0, name="span.name"), SamplingRule(sample_rate=1.0, name="span.other"), False),
        (
            SamplingRule(sample_rate=1.0, service="my-svc", name="span.name"),
            SamplingRule(sample_rate=1.0, service="my-svc", name="span.name"),
            True,
        ),
        (
            SamplingRule(sample_rate=1.0, service="my-svc", name="span.name"),
            SamplingRule(sample_rate=0.5, service="my-svc", name="span.name"),
            False,
        ),
        (
            SamplingRule(sample_rate=1.0, service="my-svc", name="span.name"),
            SamplingRule(sample_rate=1.0, service="other", name="span.name"),
            False,
        ),
        (
            SamplingRule(sample_rate=1.0, service="my-svc", name="span.name"),
            SamplingRule(sample_rate=1.0, service="my-svc", name="span.other"),
            False,
        ),
    ],
)
def test_sampling_rule_eq(rule_1, rule_2, expected_to_be_equal):
    assert bool(rule_1 == rule_2) == expected_to_be_equal


@pytest.mark.parametrize("rules", ["", "[]"])
def test_set_sampling_rules_empty(rules):
    sampler = DatadogSampler(rules=[SamplingRule(sample_rate=0.5)])

    with mock.patch("ddtrace._trace.sampler.log") as mock_log:
        sampler.set_sampling_rules(rules)

    assert sampler.rules == []
    mock_log.error.assert_not_called()


def test_sampling_rule_init_via_env():
    with override_global_config(dict(_trace_sampling_rules='[{"sample_rate":1.0,"service":"xyz","name":"abc"}]')):
        sampling_rule = DatadogSampler().rules
        assert sampling_rule[0].sample_rate == 1.0, "DatadogSampler initializes one rule from envvar"
        assert sampling_rule[0].service.pattern == "xyz"
        assert sampling_rule[0].name.pattern == "abc"
        assert len(sampling_rule) == 1

    with override_global_config(
        dict(
            _trace_sampling_rules='[{"sample_rate":1.0,"service":"xyz","name":"abc"}, \
            {"sample_rate":0.5,"service":"my-service","name":"my-name"}]'
        ),
    ):
        sampling_rule = DatadogSampler().rules
        assert sampling_rule[0].sample_rate == 1.0, "DatadogSampler initializes from envvar containing multiple rules"
        assert sampling_rule[0].service.pattern == "xyz"
        assert sampling_rule[0].name.pattern == "abc"

        assert sampling_rule[1].sample_rate == 0.5, "DatadogSampler initializes from envvar containing multiple rules"
        assert sampling_rule[1].service.pattern == "my-service"
        assert sampling_rule[1].name.pattern == "my-name"
        assert len(sampling_rule) == 2

    with override_global_config(
        dict(
            _trace_sampling_rules='[{"sample_rate":1.0,"service":"xyz","name":"abc","resource":"def"}, \
                {"sample_rate":0.5,"service":"my-service","name":"my-name","resource":"ghi"}]'
        ),
    ):
        sampling_rule = DatadogSampler().rules
        assert sampling_rule[0].sample_rate == 1.0, "DatadogSampler initializes from envvar containing multiple rules"
        assert sampling_rule[0].service.pattern == "xyz"
        assert sampling_rule[0].name.pattern == "abc"
        assert sampling_rule[0].resource.pattern == "def"

        assert sampling_rule[1].sample_rate == 0.5, "DatadogSampler initializes from envvar containing multiple rules"
        assert sampling_rule[1].service.pattern == "my-service"
        assert sampling_rule[1].name.pattern == "my-name"
        assert sampling_rule[1].resource.pattern == "ghi"
        assert len(sampling_rule) == 2

    with override_global_config(
        dict(
            _trace_sampling_rules='\
                [{"sample_rate":1.0,"service":"xyz","name":"abc","resource":"def","tags":{"ghi":"jkl"}}, \
                {"sample_rate":0.5,"service":"my-service","name":"my-name","resource":"ghi"}]'
        ),
    ):
        sampling_rule = DatadogSampler().rules
        assert sampling_rule[0].sample_rate == 1.0, "DatadogSampler initializes from envvar containing multiple rules"
        assert sampling_rule[0].service.pattern == "xyz"
        assert sampling_rule[0].name.pattern == "abc"
        assert sampling_rule[0].resource.pattern == "def"
        assert sampling_rule[0].tags == {"ghi": GlobMatcher("jkl")}

        assert sampling_rule[1].sample_rate == 0.5, "DatadogSampler initializes from envvar containing multiple rules"
        assert sampling_rule[1].service.pattern == "my-service"
        assert sampling_rule[1].name.pattern == "my-name"
        assert sampling_rule[1].resource.pattern == "ghi"
        assert sampling_rule[1].tags == {}
        assert len(sampling_rule) == 2

    with override_global_config(dict(_trace_sampling_rules='[{"sample_rate":1.0}]')):
        sampling_rule = DatadogSampler().rules
        assert sampling_rule[0].sample_rate == 1.0, "DatadogSampler initializes from envvar with only sample_rate set"
        assert sampling_rule[0].service is None
        assert sampling_rule[0].name is None
        assert len(sampling_rule) == 1

    with override_global_config(dict(_trace_sampling_rules='[{"sample_rate":1.0,"service":"xyz"}]')):
        sampling_rule = DatadogSampler().rules
        assert sampling_rule[0].sample_rate == 1.0, "DatadogSampler initializes from envvar without name set"
        assert sampling_rule[0].service.pattern == "xyz"
        assert sampling_rule[0].name is None
        assert len(sampling_rule) == 1

    with override_global_config(dict(_trace_sampling_rules='[{"sample_rate":1.0,"name":"abc"}]')):
        sampling_rule = DatadogSampler().rules
        assert sampling_rule[0].sample_rate == 1.0, "DatadogSampler initializes from envvar without service set"
        assert sampling_rule[0].service is None
        assert sampling_rule[0].name.pattern == "abc"
        assert len(sampling_rule) == 1

    with override_global_config(dict(_trace_sampling_rules='[{"sample_rate":1.0,"resource":"def"}]')):
        sampling_rule = DatadogSampler().rules
        assert sampling_rule[0].sample_rate == 1.0, "DatadogSampler initializes from envvar with only resource set"
        assert sampling_rule[0].service is None
        assert sampling_rule[0].name is None
        assert sampling_rule[0].resource.pattern == "def"
        assert len(sampling_rule) == 1

    with override_global_config(dict(_trace_sampling_rules='[{"sample_rate":1.0,"tags":{"def": "def"}}]')):
        sampling_rule = DatadogSampler().rules
        assert sampling_rule[0].sample_rate == 1.0, "DatadogSampler initializes from envvar with only tags set"
        assert sampling_rule[0].service is None
        assert sampling_rule[0].name is None
        assert sampling_rule[0].resource is None
        assert sampling_rule[0].tags == {"def": GlobMatcher("def")}
        assert len(sampling_rule) == 1

    # The following error handling tests use assertions on the json items instead of the returned string due
    # to Python's undefined ordering of dictionary keys

    with override_global_config(dict(_trace_sampling_rules='[{"sample_rate":2.0,"service":"xyz","name":"abc"}]')):
        sampling_rules = DatadogSampler().rules
    assert sampling_rules[0].sample_rate == 1

    with mock.patch("ddtrace._trace.sampler.log") as mock_log:
        with override_global_config(dict(_trace_sampling_rules='[{"service":"xyz","name":"abc"}]')):
            sampling_rule = DatadogSampler().rules
    mock_log.error.assert_has_calls(
        [
            mock.call(
                "No sample_rate provided for sampling rule: %s. Skipping.",
                {"service": "xyz", "name": "abc"},
                extra={"send_to_telemetry": False},
            )
        ]
    )

    with mock.patch("ddtrace._trace.sampler.log") as mock_log:
        with override_global_config(dict(_trace_sampling_rules='["sample_rate":1.0,"service":"xyz","name":"abc"]')):
            sampling_rule = DatadogSampler().rules
    assert sampling_rule == []
    mock_log.error.assert_has_calls(
        [
            mock.call(
                "Failed to apply all sampling rules. Rules=%s, Applied=%s",
                '["sample_rate":1.0,"service":"xyz","name":"abc"]',
                [],
                exc_info=True,
                extra={"send_to_telemetry": False},
            )
        ]
    )


@pytest.mark.parametrize(
    "span,rule,span_expected_to_match_rule",
    [
        (create_span(name=name), SamplingRule(sample_rate=1, name=pattern), expected_to_match)
        for name, pattern, expected_to_match in [
            ("test.span", None, True),
            ("test.span", "test.span", True),
            ("test.span", "test_span", False),
        ]
    ],
)
def test_sampling_rule_matches_name(span, rule, span_expected_to_match_rule):
    assert rule.matches(span) is span_expected_to_match_rule, f"{rule} -> {span} -> {span_expected_to_match_rule}"


@pytest.mark.parametrize(
    "span,rule,span_expected_to_match_rule",
    [
        (create_span(service=service), SamplingRule(sample_rate=1, service=pattern), expected_to_match)
        for service, pattern, expected_to_match in [
            ("my-service", None, True),
            (None, "tests.tracer", True),
            ("tests.tracer", "my-service", False),
            ("my-service", "my-service", True),
            ("my-service", "my_service", False),
        ]
    ],
)
def test_sampling_rule_matches_service(span, rule, span_expected_to_match_rule):
    assert rule.matches(span) is span_expected_to_match_rule, f"{rule} -> {span} -> {span_expected_to_match_rule}"


@pytest.mark.parametrize(
    "span,rule,span_expected_to_match_rule",
    [
        # All match
        (
            create_span(
                name="test.span",
                service="my-service",
            ),
            SamplingRule(
                sample_rate=1,
                name="test.span",
                service="my-*",
            ),
            True,
        ),
        # All match,  but sample rate of 0%
        # DEV: We are checking if it is a match, not computing sampling rate, sample_rate=0 is not considered
        (
            create_span(
                name="test.span",
                service="my-service",
            ),
            SamplingRule(
                sample_rate=0,
                name="test.span",
                service="my-*",
            ),
            True,
        ),
        # Name doesn't match
        (
            create_span(
                name="test.span",
                service="my-service",
            ),
            SamplingRule(
                sample_rate=1,
                name="test_span",
                service="my-*",
            ),
            False,
        ),
        # Service doesn't match
        (
            create_span(
                name="test.span",
                service="my-service",
            ),
            SamplingRule(
                sample_rate=1,
                name="test.span",
                service="service-",
            ),
            False,
        ),
    ],
)
def test_sampling_rule_matches(span, rule, span_expected_to_match_rule):
    assert rule.matches(span) is span_expected_to_match_rule, f"{rule} -> {span} -> {span_expected_to_match_rule}"


@pytest.mark.subprocess(
    parametrize={"DD_TRACE_128_BIT_TRACEID_GENERATION_ENABLED": ["true", "false"]},
)
def test_sampling_rule_sample():
    from ddtrace._trace.sampling_rule import SamplingRule
    from ddtrace.trace import Span

    for sample_rate in [0.01, 0.1, 0.15, 0.25, 0.5, 0.75, 0.85, 0.9, 0.95, 0.991]:
        rule = SamplingRule(sample_rate=sample_rate)

        iterations = int(1e4 / sample_rate)
        sampled = sum(rule.sample(Span(name=str(i))) for i in range(iterations))

        deviation = abs(sampled - (iterations * sample_rate)) / (iterations * sample_rate)
        assert deviation < 0.05, (
            "Actual sample rate should be within 5 percent of set sample "
            "rate (actual: %f, set: %f, sampled count: %f)" % (deviation, sample_rate, sampled)
        )


def test_sampling_rule_sample_rate_1():
    rule = SamplingRule(sample_rate=1)

    iterations = int(1e4)
    assert all(rule.sample(Span(name=str(i))) for i in range(iterations)), (
        "SamplingRule with rate=1 should always keep samples"
    )


def test_sampling_rule_sample_rate_0():
    rule = SamplingRule(sample_rate=0)

    iterations = int(1e4)
    assert sum(rule.sample(Span(name=str(i))) for i in range(iterations)) == 0, (
        "SamplingRule with rate=0 should never keep samples"
    )


def test_datadog_sampler_sample_discard_true_on_rejected_trace():
    """discard=True + rejected -> sample_or_discard reports discard=True."""
    sampler = DatadogSampler(rules=[SamplingRule(sample_rate=0.0, discard=True)])
    sampled, discard = sampler.sample_or_discard(Span(name="test.span"))
    assert sampled is False
    assert discard is True


def test_datadog_sampler_sample_discard_false_when_sampled():
    """discard=True only matters for rejected chunks; a kept chunk reports discard=False."""
    sampler = DatadogSampler(rules=[SamplingRule(sample_rate=1.0, discard=True)])
    sampled, discard = sampler.sample_or_discard(Span(name="test.span"))
    assert sampled is True
    assert discard is False


def test_datadog_sampler_sample_discard_false_by_default():
    """discard=False (default) + rejected -> unchanged legacy behavior: kept with reject priority."""
    sampler = DatadogSampler(rules=[SamplingRule(sample_rate=0.0)])
    sampled, discard = sampler.sample_or_discard(Span(name="test.span"))
    assert sampled is False
    assert discard is False


def test_datadog_sampler_sample_public_api_unchanged():
    """DatadogSampler.sample(span) -> bool keeps its public signature/behavior."""
    sampler = DatadogSampler(rules=[SamplingRule(sample_rate=0.0, discard=True)])
    assert sampler.sample(Span(name="test.span")) is False


@pytest.mark.subprocess(
    env={"DD_TRACE_RATE_LIMIT": "2", "DD_TRACE_SAMPLING_RULES": ""},
    err=b"DD_TRACE_RATE_LIMIT is set to 2 and DD_TRACE_SAMPLING_RULES is not set. "
    b"Tracer rate limiting is only applied to spans that match tracer sampling rules. "
    b"All other spans will be rate limited by the Datadog Agent via DD_APM_MAX_TPS.\n",
)
def test_rate_limit_without_sampling_rules_warning():
    from ddtrace import config

    assert config._trace_rate_limit == 2


@pytest.mark.subprocess(
    env={
        "DD_TRACE_PARTIAL_FLUSH_ENABLED": "true",
        "DD_TRACE_PARTIAL_FLUSH_MIN_SPANS": "5",
        "DD_TRACE_SAMPLING_RULES": '[{"sample_rate":0, "name":"root_span"}, {"sample_rate":1, "name":"child_span1"}]',
    },
)
def test_partial_flush_with_sampling_rules():
    """
    Detects a bug where the local root span is not used to make sampling decisions when a trace is partially flushed.
    """
    from ddtrace import tracer

    with tracer.trace("root_span") as root_span:
        with tracer.trace("child_span1") as child_span1:
            for _ in range(4):
                with tracer.trace("span"):
                    pass

        with tracer.trace("child_span2") as child_span2:
            for _ in range(4):
                with tracer.trace("span"):
                    pass

    assert root_span.get_metric("_dd.rule_psr") == 0, repr(root_span)
    assert child_span1.get_metric("_dd.py.partial_flush") == 5, repr(child_span1)
    assert child_span2.get_metric("_dd.py.partial_flush") == 5, repr(child_span2)

    for span in (root_span, child_span1, child_span2):
        assert span.context.sampling_priority == -1, repr(span)


def test_datadog_sampler_init():
    sampler = DatadogSampler()
    assert sampler.rules == [], "DatadogSampler initialized with no arguments should hold no rules"
    assert isinstance(sampler.limiter, RateLimiter), (
        "DatadogSampler initialized with no arguments should hold a RateLimiter"
    )
    assert sampler.limiter.rate_limit == DEFAULT_SAMPLING_RATE_LIMIT, (
        "DatadogSampler initialized with no arguments should hold a RateLimiter with the default limit"
    )

    rule = SamplingRule(sample_rate=1)
    sampler = DatadogSampler(rules=[rule])
    assert sampler.rules == [rule], "DatadogSampler initialized with a rule should hold that rule"
    assert sampler.limiter.rate_limit == DEFAULT_SAMPLING_RATE_LIMIT, (
        "DatadogSampler initialized with a rule should hold the default rate limit"
    )

    sampler = DatadogSampler(rate_limit=10)
    assert sampler.limiter.rate_limit == 10, "DatadogSampler initialized with a rate limit should hold that rate limit"

    with override_global_config(dict(_trace_rate_limit="invalid-limit")):
        with pytest.raises(ValueError):
            DatadogSampler()

    rule_1 = SamplingRule(sample_rate=1)
    rule_2 = SamplingRule(sample_rate=0.5, service="test")
    rule_3 = SamplingRule(sample_rate=0.25, name="flask.request")
    sampler = DatadogSampler(rules=[rule_1, rule_2, rule_3])
    assert sampler.rules == [
        rule_1,
        rule_2,
        rule_3,
    ], "DatadogSampler holds rules in the order they were given during initialization"


def test_datadog_sampler_sample_no_rules(tracer, test_spans):
    tracer._sampler = DatadogSampler()
    tracer.trace("test").finish()
    spans = test_spans.pop()
    assert len(spans) == 1, "Span should have been written"
    assert_sampling_decision_tags(
        spans[0],
        sampling_priority=AUTO_KEEP,
        trace_tag=f"-{SamplingMechanism.DEFAULT}",
    )
    assert spans[0].get_metric(_SAMPLING_AGENT_DECISION) is None
    assert spans[0].get_metric(_SAMPLING_LIMIT_DECISION) is None
    assert spans[0].get_metric(_SAMPLING_RULE_DECISION) is None


@pytest.mark.parametrize(
    "agent_rates, expected_rate",
    [
        ({"service:,env:": 0.25}, 0.25),
        ({"service:,env:": 0.25, "service:test,env:": 0.75}, 0.75),
    ],
)
def test_datadog_sampler_agent_rate_for_unmatched_rule(agent_rates, expected_rate):
    sampler = DatadogSampler(rules=[SamplingRule(sample_rate=0.0, service="other")])
    sampler.update_rate_by_service_sample_rates(agent_rates)
    span = Span("span", service="test")

    with mock.patch("ddtrace._trace.sampler.RateSampler.sample", return_value=True):
        assert sampler.sample(span) is True

    assert_sampling_decision_tags(
        span,
        agent=expected_rate,
        trace_tag=f"-{SamplingMechanism.AGENT_RATE_BY_SERVICE}",
    )
    assert span.context.sampling_priority == AUTO_KEEP


class MatchSample(SamplingRule):
    def matches(self, span):
        return True

    def sample(self, span):
        return True


class NoMatch(SamplingRule):
    def matches(self, span):
        return False

    def sample(self, span):
        return True


class MatchNoSample(SamplingRule):
    def matches(self, span):
        return True

    def sample(self, span):
        return False


@pytest.mark.parametrize(
    "sampler, sampling_priority, sampling_mechanism, rule, limit",
    [
        (
            DatadogSampler(
                rules=[
                    NoMatch(0.5),
                    NoMatch(0.5),
                    NoMatch(0.5),
                ],
            ),
            AUTO_KEEP,
            SamplingMechanism.DEFAULT,
            None,
            None,
        ),
        (
            DatadogSampler(
                rules=[
                    NoMatch(0.5),
                    NoMatch(0.5),
                    MatchSample(0.5),
                ],
            ),
            USER_KEEP,
            SamplingMechanism.LOCAL_USER_TRACE_SAMPLING_RULE,
            0.5,
            1.0,
        ),
        (
            DatadogSampler(
                rules=[
                    MatchSample(0.5),
                    MatchNoSample(0.5),
                    MatchNoSample(0.5),
                ],
            ),
            USER_KEEP,
            SamplingMechanism.LOCAL_USER_TRACE_SAMPLING_RULE,
            0.5,
            1.0,
        ),
        (
            DatadogSampler(
                rules=[
                    NoMatch(0.5),
                    MatchNoSample(0.5),
                    NoMatch(0.5),
                ],
            ),
            USER_REJECT,
            SamplingMechanism.LOCAL_USER_TRACE_SAMPLING_RULE,
            0.5,
            None,
        ),
        (
            DatadogSampler(
                rules=[
                    MatchSample(1),
                ],
            ),
            USER_KEEP,
            SamplingMechanism.LOCAL_USER_TRACE_SAMPLING_RULE,
            1,
            1.0,
        ),
        (
            DatadogSampler(
                rules=[
                    MatchSample(1),
                ],
                rate_limit=0,
            ),
            USER_REJECT,
            SamplingMechanism.LOCAL_USER_TRACE_SAMPLING_RULE,
            1,
            0.0,
        ),
        (
            DatadogSampler(
                rules=[SamplingRule(sample_rate=0, name="span")],
            ),
            USER_REJECT,
            SamplingMechanism.LOCAL_USER_TRACE_SAMPLING_RULE,
            0,
            None,
        ),
        (  # Regression test for https://github.com/DataDog/dd-trace-py/issues/12775
            # We should not match None values with ?* patterns.
            DatadogSampler(
                rules=[SamplingRule(sample_rate=0, name="?*", resource="?*", service="?*", tags={"key": "?*"})],
            ),
            AUTO_KEEP,
            SamplingMechanism.DEFAULT,
            None,
            None,
        ),
    ],
)
def test_datadog_sampler_sample_rules(sampler, sampling_priority, sampling_mechanism, rule, limit, tracer, test_spans):
    tracer._sampler = sampler
    tracer.trace("span").finish()
    spans = test_spans.pop()
    assert len(spans) > 0, "A tracer using DatadogSampler should always emit its spans"
    span = spans[0]
    assert span.context.sampling_priority is not None, (
        "A span emitted from a tracer using DatadogSampler should always have the 'sampled' flag set"
    )
    trace_tag = "-%d" % sampling_mechanism if sampling_mechanism is not None else None
    assert_sampling_decision_tags(span, sampling_priority=sampling_priority, trace_tag=trace_tag)
    assert span.get_metric(_SAMPLING_RULE_DECISION) == rule
    assert span.get_metric(_SAMPLING_LIMIT_DECISION) == limit


def test_datadog_sampler_tracer_child(tracer, test_spans):
    rule = SamplingRule(sample_rate=1.0)
    sampler = DatadogSampler(rules=[rule])
    tracer._sampler = sampler

    with tracer.trace("parent.span"):
        tracer.trace("child.span").finish()

    spans = test_spans.pop()
    assert len(spans) == 2, "A tracer using a DatadogSampler should emit all of its spans"
    assert_sampling_decision_tags(
        spans[0],
        rule=1.0,
        limit=1.0,
        sampling_priority=USER_KEEP,
        trace_tag=f"-{SamplingMechanism.LOCAL_USER_TRACE_SAMPLING_RULE}",
    )
    assert_sampling_decision_tags(
        spans[1],
        trace_tag=f"-{SamplingMechanism.LOCAL_USER_TRACE_SAMPLING_RULE}",
    )
    assert spans[1].get_metric(_SAMPLING_AGENT_DECISION) is None
    assert spans[1].get_metric(_SAMPLING_RULE_DECISION) is None
    assert spans[1].get_metric(_SAMPLING_LIMIT_DECISION) is None


def test_datadog_sampler_tracer_start_span(tracer, test_spans):
    rule = SamplingRule(sample_rate=1.0)
    sampler = DatadogSampler(rules=[rule])
    tracer._sampler = sampler
    tracer.start_span("test.span").finish()
    spans = test_spans.pop()
    assert len(spans) == 1, "A tracer using a DatadogSampler should emit all of its spans"
    assert_sampling_decision_tags(
        spans[0],
        rule=1.0,
        limit=1.0,
        sampling_priority=USER_KEEP,
        trace_tag=f"-{SamplingMechanism.LOCAL_USER_TRACE_SAMPLING_RULE}",
    )


@pytest.mark.parametrize("priority_sampler", [DatadogSampler()])
def test_update_rate_by_service_sample_rates(priority_sampler):
    cases = [
        {
            "service:,env:": 1,
        },
        {
            "service:,env:": 1,
            "service:mcnulty,env:dev": 0.33,
            "service:postgres,env:dev": 0.7,
        },
        {
            "service:,env:": 1,
            "service:mcnulty,env:dev": 0.25,
            "service:postgres,env:dev": 0.5,
            "service:redis,env:prod": 0.75,
        },
    ]

    for given_rates in cases:
        priority_sampler.update_rate_by_service_sample_rates(given_rates)
        actual_rates = {}
        for k, v in priority_sampler._agent_based_samplers.items():
            actual_rates[k] = v.sample_rate
        assert given_rates == actual_rates, "sampler should store the rates it's given"
    # It's important to also test in reverse mode for we want to make sure key deletion
    # works as well as key insertion (and doing this both ways ensures we trigger both cases)
    cases.reverse()
    for given_rates in cases:
        priority_sampler.update_rate_by_service_sample_rates(given_rates)
        actual_rates = {}
        for k, v in priority_sampler._agent_based_samplers.items():
            actual_rates[k] = v.sample_rate
        assert given_rates == actual_rates, "sampler should store the rates it's given"


@pytest.fixture()
def span():
    yield Span("test")


@pytest.mark.parametrize(
    "sampling_mechanism,expected",
    [
        (SamplingMechanism.AGENT_RATE_BY_SERVICE, "-1"),
        (SamplingMechanism.LOCAL_USER_TRACE_SAMPLING_RULE, "-3"),
        (SamplingMechanism.DEFAULT, "-0"),
        (SamplingMechanism.MANUAL, "-4"),
    ],
)
def test_trace_tag(span, sampling_mechanism, expected):
    span._set_sampling_decision_maker(sampling_mechanism)
    assert span.context._meta["_dd.p.dm"] == expected


@pytest.mark.parametrize(
    "sample_rate,expected_ksr",
    [
        (1.0, "1"),
        (0.5, "0.5"),
        (0.000001, "0.000001"),
        (0.0000001, "0"),
        (0.0000005, "0.000001"),
        (0.7654321, "0.765432"),
    ],
    ids=[
        "rate_1_strips_trailing_zeros",
        "simple_rate",
        "six_decimal_precision_boundary",
        "below_precision_rounds_to_zero",
        "rounds_up_to_one_millionth",
        "truncation_at_six_decimals",
    ],
)
def test_ksr_formatting(span, sample_rate, expected_ksr):
    """_dd.p.ksr is formatted with up to 6 decimal digits, trailing zeros stripped, no scientific notation."""
    from ddtrace.internal.sampling import KNUTH_SAMPLE_RATE_KEY
    from ddtrace.internal.sampling import SamplingMechanism
    from ddtrace.internal.sampling import _set_sampling_tags

    _set_sampling_tags(
        span,
        True,
        sample_rate,
        SamplingMechanism.LOCAL_USER_TRACE_SAMPLING_RULE,
        probabilistic_decision=True,
    )
    assert span._get_str_attribute(KNUTH_SAMPLE_RATE_KEY) == expected_ksr


@pytest.mark.parametrize(
    "argument,key",
    [
        ("agent", _SAMPLING_AGENT_DECISION),
        ("limit", _SAMPLING_LIMIT_DECISION),
        ("rule", _SAMPLING_RULE_DECISION),
        ("sampling_priority", _SAMPLING_PRIORITY_KEY),
    ],
)
def test_sampling_assertions_check_zero(argument: str, key: str) -> None:
    span = Span("assertion-check")
    span._set_attribute(key, 1)
    with pytest.raises(AssertionError):
        assert_sampling_decision_tags(
            span,
            agent=0 if argument == "agent" else None,
            limit=0 if argument == "limit" else None,
            rule=0 if argument == "rule" else None,
            sampling_priority=0 if argument == "sampling_priority" else None,
        )


def test_sampling_assertions_skip_unspecified_metrics() -> None:
    span = Span("assertion-check")
    for key in (_SAMPLING_AGENT_DECISION, _SAMPLING_LIMIT_DECISION, _SAMPLING_RULE_DECISION, _SAMPLING_PRIORITY_KEY):
        span._set_attribute(key, 1)
    assert_sampling_decision_tags(span)
    assert_sampling_decision_tags(span, agent=None, limit=None, rule=None, sampling_priority=None)


@pytest.mark.parametrize(
    "rule_service,expect_agent_sampler",
    [
        ("other-service", True),
        ("my-service", False),
    ],
)
def test_datadog_sampler_debug_logging_guarded(
    caplog: pytest.LogCaptureFixture,
    rule_service: str,
    expect_agent_sampler: bool,
) -> None:
    class _SpySamplingRule(SamplingRule):
        def __init__(self, *args, **kwargs) -> None:
            super().__init__(*args, **kwargs)
            self.format_calls = 0

        def __repr__(self) -> str:
            self.format_calls += 1
            return super().__repr__()

        def __str__(self) -> str:
            self.format_calls += 1
            return super().__repr__()

    class _SpyRateSampler(RateSampler):
        def __init__(self, *args, **kwargs) -> None:
            super().__init__(*args, **kwargs)
            self.format_calls = 0

        def __repr__(self) -> str:
            self.format_calls += 1
            return super().__repr__()

        def __str__(self) -> str:
            self.format_calls += 1
            return super().__repr__()

    rule = _SpySamplingRule(sample_rate=1.0, service=rule_service)
    agent_sampler = _SpyRateSampler(sample_rate=1.0)
    sampler = DatadogSampler(rules=[rule], rate_limit=-1)
    sampler._agent_based_samplers[DatadogSampler._default_key] = agent_sampler
    rule.format_calls = 0
    agent_sampler.format_calls = 0

    span_disabled = Span(name="test.span", service="my-service", trace_id=12345)
    span_enabled = Span(name="test.span", service="my-service", trace_id=12345)

    logger_name = "ddtrace._trace.sampler"
    with caplog.at_level(logging.INFO, logger=logger_name):
        caplog.clear()
        decision_disabled = sampler.sample_or_discard(span_disabled)

    assert rule.format_calls == 0
    assert agent_sampler.format_calls == 0
    assert not [r for r in caplog.records if r.name == logger_name]

    with caplog.at_level(logging.DEBUG, logger=logger_name):
        caplog.clear()
        decision_enabled = sampler.sample_or_discard(span_enabled)

    assert rule.format_calls > 0
    if expect_agent_sampler:
        assert agent_sampler.format_calls > 0
    else:
        assert agent_sampler.format_calls == 0

    sampler_records = [r for r in caplog.records if r.name == logger_name]
    assert len(sampler_records) == 1
    assert "Sampling decision applied to" in sampler_records[0].message
    assert "SamplingRule(" in sampler_records[0].message
    if expect_agent_sampler:
        assert "RateSampler(" in sampler_records[0].message

    assert decision_disabled == decision_enabled == (True, False)
    assert span_disabled.context.sampling_priority == span_enabled.context.sampling_priority
    assert span_disabled.get_tags() == span_enabled.get_tags()
    assert span_disabled.get_metrics() == span_enabled.get_metrics()
    assert span_disabled.context._meta == span_enabled.context._meta

    if expect_agent_sampler:
        assert span_disabled.context.sampling_priority == AUTO_KEEP
        assert_sampling_decision_tags(
            span_disabled,
            agent=1.0,
            trace_tag=f"-{SamplingMechanism.AGENT_RATE_BY_SERVICE}",
        )
    else:
        assert span_disabled.context.sampling_priority == USER_KEEP
        assert_sampling_decision_tags(
            span_disabled,
            rule=1.0,
            limit=1.0,
            trace_tag=f"-{SamplingMechanism.LOCAL_USER_TRACE_SAMPLING_RULE}",
        )
