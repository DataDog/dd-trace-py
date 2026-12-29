"""One-click model change: a Datadog Feature Flag swaps the model on eligible LLM calls.

These tests are the specification for the feature. Each pairs a flag configuration with a piece of
instrumented code and states what the provider should actually receive, because the product has two
properties that are easy to break and expensive to get wrong:

- the application must keep working, whatever the flag says or fails to say;
- the model on the wire and the model the span records must agree, or the experiment is
  measuring an arm the request never used.

Flag configurations are delivered through the real Feature Flags ingestion path, so the real
evaluator does the targeting and the bucketing. Mocks appear only for the few conditions that path
cannot produce - an evaluation raising, a provider failing to register.
"""

import asyncio
from contextlib import contextmanager
from enum import Enum
import os
import threading
from unittest import mock

import pytest

from ddtrace.internal.settings._core import ValueSource
import ddtrace.internal.settings.openfeature as ffe_settings
from ddtrace.llmobs._constants import LLMOBS_STRUCT
from ddtrace.llmobs._model_ab import flag_key_for_ml_app
from ddtrace.llmobs._model_ab import resolve as resolve_module
from ddtrace.llmobs._model_ab import resolve_subject
from ddtrace.llmobs._model_ab.eligibility import check_eligibility
from ddtrace.llmobs._utils import _get_llmobs_data_metastruct
from ddtrace.llmobs._utils import get_llmobs_tags
from tests.llmobs._model_ab_utils import ML_APP
from tests.llmobs._model_ab_utils import ORIGINAL
from tests.llmobs._model_ab_utils import REPLACEMENT
from tests.llmobs._model_ab_utils import CapturedRequests
from tests.llmobs._model_ab_utils import ModelABCase
from tests.llmobs._model_ab_utils import ProviderError
from tests.llmobs._model_ab_utils import assert_model_ab_fields
from tests.llmobs._model_ab_utils import assert_wire_and_fields
from tests.llmobs._model_ab_utils import create_model_ab_flag
from tests.llmobs._model_ab_utils import create_subject_flag
from tests.llmobs._model_ab_utils import openai_chat
from tests.llmobs._model_ab_utils import openai_chat_async
from tests.llmobs._model_ab_utils import openai_raw_response_stream
from tests.llmobs._model_ab_utils import parametrize_cases
from tests.openfeature.config_helpers import create_config
from tests.utils import override_global_config


# Written out rather than derived from flag_key_for_ml_app: the expected key format is part of the
# contract (UI builds the same key independently), so deriving it from the code under test would
# make every case below agree with whatever that function happened to return.
FLAG_KEY = "__llmobs__.model.test-model-ab-app"
OTHER_ML_APP = "test-model-ab-other"
OTHER_FLAG_KEY = "__llmobs__.model.test-model-ab-other"
VARIANT = "v-4o-mini"
EXPERIMENT_ID = "80de3c96-7972-55df-a28b-152dd33e806a"

# The base model is recorded for every eligible call.
ELIGIBLE_FIELDS = {LLMOBS_STRUCT.AB_BASE_MODEL: ORIGINAL}
EXPERIMENT_FIELDS = {**ELIGIBLE_FIELDS, LLMOBS_STRUCT.AB_EXPERIMENT_ID: EXPERIMENT_ID}


# ---------------------------------------------------------------------------
# Fixtures and helpers
# ---------------------------------------------------------------------------


@pytest.fixture(scope="session", autouse=True)
def require_openfeature_sdk():
    """Fail loudly if openfeature-sdk is missing, rather than testing a no-op provider.

    Without the package DataDogProvider degrades to a warning-only stub, and every assertion in this
    module about "no override happened" would pass for the wrong reason. A skip would hide that, so
    this fails.
    """
    try:
        import openfeature.api  # noqa: F401
    except ImportError:
        pytest.fail("openfeature-sdk is required by the model A/B tests; add it to this venv")


@pytest.fixture
def ddtrace_global_config():
    # DD_ENV must be set: Feature Flags are scoped by environment, and a call without one is not
    # eligible for model A/B at all (see TestEligibility).
    return {"_llmobs_ml_app": ML_APP, "env": "staging"}


@pytest.fixture(autouse=True)
def reset_feature_flag_state():
    """Clear every piece of process-global flag state around each test.

    This suite runs under pytest-xdist, and the OpenFeature provider registry, the ingested flag
    config and the provider instance list are all process-global. Without this the suite becomes
    order-dependent and a configuration delivered by one test leaks into the next.
    """
    from ddtrace.internal.openfeature._config import _set_ffe_config

    _set_ffe_config(None)
    yield
    _set_ffe_config(None)
    try:
        from openfeature import api

        api.clear_providers()
    except Exception:
        pass


@contextmanager
def remote_config_flag_source():
    """Flags load as if DD_FEATURE_FLAGS_CONFIGURATION_SOURCE=remote_config were set.

    Tests deliver flags locally; the default agentless source would poll Datadog's CDN from a background thread.
    """
    config = ffe_settings.config
    with (
        mock.patch.object(config, "configuration_source", ffe_settings.REMOTE_CONFIG),
        mock.patch.dict(config._value_source, {ffe_settings._SOURCE_ENV: ValueSource.ENV_VAR}),
    ):
        assert ffe_settings.resolve_configuration_source(config) == ffe_settings.REMOTE_CONFIG
        yield


@pytest.fixture
def model_ab_enabled():
    with override_global_config({"_llmobs_model_ab_enabled": True}), remote_config_flag_source():
        yield


@pytest.fixture
def captured():
    return CapturedRequests()


def model_flag_targeting_keys(context_mock):
    """Targeting keys the model flag was evaluated with; the subject flag is evaluated without one."""
    return [c.kwargs["targeting_key"] for c in context_mock.call_args_list if "targeting_key" in c.kwargs]


def deliver(flag):
    """Deliver a flag configuration through the real ingestion path."""
    from ddtrace.internal.openfeature._native import process_ffe_configuration

    process_ffe_configuration(create_config(*flag))


def swap_flag(original=ORIGINAL, replacement=REPLACEMENT, **kwargs):
    """A flag whose single variant swaps ``original`` for ``replacement``."""
    return create_model_ab_flag(FLAG_KEY, original, {VARIANT: replacement}, **kwargs)


@contextmanager
def flag_condition(case):
    """Set up a case's flag, including the conditions the real evaluator cannot produce."""
    if case.flag is not None:
        deliver(case.flag)
        yield
    elif case.flag_error == "raises":
        # A provider that blows up mid-evaluation. The feature must swallow this.
        with mock.patch(
            "ddtrace.llmobs._model_ab.resolve.resolve_assignment",
            side_effect=RuntimeError("flag service exploded"),
        ):
            yield
    else:
        # "no-config" and "provider-not-ready" are the same state: nothing was ever delivered, and
        # the autouse reset already left the config empty.
        yield


def llm_spans(test_spans):
    spans = [span for trace in test_spans.pop_traces() for span in trace]
    return [span for span in spans if span.name.startswith("openai")]


def one_llm_span(test_spans):
    spans = llm_spans(test_spans)
    assert len(spans) == 1, "expected exactly one LLM span, got %s" % [span.name for span in spans]
    return spans[0]


# ---------------------------------------------------------------------------
# The flag matrix
# ---------------------------------------------------------------------------

CASES = [
    ModelABCase(
        id="treatment_swaps_the_model",
        flag=swap_flag(),
        expect_models_sent=(REPLACEMENT,),
    ),
    ModelABCase(
        id="control_keeps_the_model",
        flag=create_model_ab_flag(FLAG_KEY, ORIGINAL, {"control": None}),
    ),
    ModelABCase(
        id="malformed_experiment_key_does_not_prevent_the_swap",
        flag=swap_flag(allocation_key="experiment-not-a-uuid"),
        expect_models_sent=(REPLACEMENT,),
    ),
    ModelABCase(
        id="allocation_targeting_another_model_is_ignored",
        flag=swap_flag(original="gpt-4o"),
    ),
    ModelABCase(
        id="no_flag_delivered_leaves_the_request_alone",
        flag_error="no-config",
    ),
    ModelABCase(
        id="disabled_flag_leaves_the_request_alone",
        flag=swap_flag(enabled=False),
    ),
    ModelABCase(
        id="flag_for_another_ml_app_is_ignored",
        flag=create_model_ab_flag(OTHER_FLAG_KEY, ORIGINAL, {VARIANT: REPLACEMENT}),
    ),
    ModelABCase(
        id="evaluation_error_leaves_the_request_alone",
        flag_error="raises",
    ),
    ModelABCase(
        id="provider_not_ready_leaves_the_request_alone",
        flag_error="provider-not-ready",
    ),
]


@parametrize_cases(CASES)
def test_model_ab_matrix(case, captured, model_ab_enabled, llmobs, test_spans):
    with flag_condition(case):
        openai_chat(captured, model=case.requested_model)

    assert_wire_and_fields(captured, one_llm_span(test_spans), case)


@pytest.mark.parametrize("replacement", [None, REPLACEMENT], ids=["control", "treatment"])
def test_model_ab_experiment_id_on_each_assigned_span(replacement, captured, model_ab_enabled, llmobs, test_spans):
    deliver(swap_flag(replacement=replacement, allocation_key=f"experiment-{EXPERIMENT_ID}"))
    with llmobs.workflow("agent") as workflow:
        openai_chat(captured, model=ORIGINAL)
        openai_chat(captured, model=ORIGINAL)

    assert captured.models == [replacement or ORIGINAL] * 2
    first, cached = llm_spans(test_spans)
    assert_model_ab_fields(first, EXPERIMENT_FIELDS)
    assert_model_ab_fields(cached, EXPERIMENT_FIELDS)
    assert_model_ab_fields(workflow, {})


def test_disabled_feature_does_not_evaluate_flags(captured, llmobs, test_spans):
    """With the feature off there must be no flag evaluation on the LLM hot path at all.

    DD_LLMOBS_MODEL_AB_ENABLED defaults to true, so this is the one place that has to turn it off
    by hand.
    """
    deliver(swap_flag())
    with override_global_config({"_llmobs_model_ab_enabled": False}):
        with mock.patch("ddtrace.llmobs._model_ab.resolve.resolve_assignment") as resolve:
            openai_chat(captured, model=ORIGINAL)

    resolve.assert_not_called()
    assert captured.models == [ORIGINAL]
    assert_model_ab_fields(one_llm_span(test_spans), {})


def test_flag_key_matches_the_expected_format():
    """The SDK and the UI build this key independently, so its format must not drift."""
    assert flag_key_for_ml_app(ML_APP) == FLAG_KEY


def test_model_ab_fields_share_one_prefix():
    """Keep the field names discoverable by the model A/B assertion helper."""
    fields = (LLMOBS_STRUCT.AB_BASE_MODEL, LLMOBS_STRUCT.AB_EXPERIMENT_ID, LLMOBS_STRUCT.AB_ERROR)
    assert all(key.startswith("ab_") for key in fields)


def test_model_ab_field_names_match_the_intake_contract():
    assert LLMOBS_STRUCT.AB_BASE_MODEL == "ab_base_model"
    assert LLMOBS_STRUCT.AB_EXPERIMENT_ID == "ab_experiment_id"
    assert LLMOBS_STRUCT.AB_ERROR == "ab_error"


def test_model_ab_base_model_normalizes_string_subclasses(captured, model_ab_enabled, llmobs, test_spans):
    class ModelName(str, Enum):
        REQUESTED = ORIGINAL

    openai_chat(captured, model=ModelName.REQUESTED)

    assert captured.models == [ORIGINAL]
    span = one_llm_span(test_spans)
    base_model = _get_llmobs_data_metastruct(span)["_dd"][LLMOBS_STRUCT.AB_BASE_MODEL]
    assert base_model == ORIGINAL
    assert type(base_model) is str  # The APM MessagePack encoder requires an exact str.


# ---------------------------------------------------------------------------
# Does the swap actually reach the provider?
# ---------------------------------------------------------------------------


class TestWireProof:
    """The assignment has to reach the request, not just the span.

    Asserting the mutated arguments is not enough. An assignment applied after the provider call has
    already been built mutates the arguments correctly and still sends the original model, which
    tags the span with an arm the request never used - the worst failure this feature has, because
    nothing errors and the experiment's data is quietly wrong. Only a real outbound request
    distinguishes "applied" from "applied in time", which is why each shape below is asserted
    against what the SDK actually put on the wire.
    """

    @pytest.mark.parametrize("stream", [False, True], ids=["unary", "streaming"])
    def test_sync_swap_reaches_the_wire(self, captured, model_ab_enabled, llmobs, test_spans, stream):
        deliver(swap_flag())
        result = openai_chat(captured, model=ORIGINAL, stream=stream)
        if stream:
            list(result)

        assert captured.models == [REPLACEMENT]
        assert_model_ab_fields(one_llm_span(test_spans), ELIGIBLE_FIELDS)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("stream", [False, True], ids=["unary", "streaming"])
    async def test_async_swap_reaches_the_wire(self, captured, model_ab_enabled, llmobs, test_spans, stream):
        """The async path is where applying the swap too late is easiest.

        A coroutine built from the request arguments captures the model at construction time, so
        mutating them afterwards changes nothing on the wire.
        """
        deliver(swap_flag())
        result = await openai_chat_async(captured, model=ORIGINAL, stream=stream)
        if stream:
            async for _ in result:
                pass

        assert captured.models == [REPLACEMENT], "the assignment was applied after the request was built"
        assert_model_ab_fields(one_llm_span(test_spans), ELIGIBLE_FIELDS)

    @pytest.mark.parametrize(
        "fail_models,expected",
        [({}, REPLACEMENT), ({REPLACEMENT: ProviderError.model_not_found(REPLACEMENT)}, ORIGINAL)],
        ids=["swapped", "fell-back"],
    )
    def test_the_apm_request_model_is_the_one_sent(self, model_ab_enabled, llmobs, test_spans, fail_models, expected):
        """The hook records openai.request.model before the swap; left alone it names the wrong model.

        LLMObs also falls back to that tag for model_name when a response carries none, so a stale
        value would attribute a variant's failures to the base model.
        """
        captured = CapturedRequests(fail_models=fail_models)
        deliver(swap_flag())
        openai_chat(captured, model=ORIGINAL)

        assert captured.models[-1] == expected
        assert one_llm_span(test_spans).get_tag("openai.request.model") == expected

    def test_streaming_model_ab_fields_survive_onto_the_finished_span(
        self, captured, model_ab_enabled, llmobs, test_spans
    ):
        """Streamed spans finish when the generator is exhausted, long after the swap is applied."""
        deliver(swap_flag())
        stream = openai_chat(captured, model=ORIGINAL, stream=True)
        list(stream)

        assert_model_ab_fields(one_llm_span(test_spans), ELIGIBLE_FIELDS)

    def test_raw_response_streaming_leaves_the_active_span_alone(self, captured, model_ab_enabled, llmobs, test_spans):
        """Raw-response streaming takes a shortcut around the tracing path, so no swap is made there.

        Frameworks such as litellm stream this way and trace the call themselves; adding a span of our
        own would record each call twice, and their span is left untagged.
        """
        deliver(swap_flag())
        with llmobs.workflow("agent") as workflow:
            response = openai_raw_response_stream(captured, model=ORIGINAL)
            list(response.parse())

        assert captured.models == [ORIGINAL]
        assert llm_spans(test_spans) == [], "raw-response streams must not add an LLM span"
        assert_model_ab_fields(workflow, {})

    def test_raw_response_streaming_outside_llmobs_adds_nothing(self, captured, model_ab_enabled, llmobs, test_spans):
        """With no active LLMObs span there is nothing to mark, and main records no span for this path."""
        deliver(swap_flag())
        response = openai_raw_response_stream(captured, model=ORIGINAL)
        list(response.parse())

        assert captured.models == [ORIGINAL]
        assert llm_spans(test_spans) == []


# ---------------------------------------------------------------------------
# Who the assignment is keyed on
# ---------------------------------------------------------------------------


class TestSubjectIdentity:
    """The flag names the subject an assignment is keyed on, and nothing else may change it.

    The subject is the targeting key the evaluator hashes and the exposure reports. Keying a call on
    another attribute than the experiment's Subject Type does not error; its exposures just fail to
    join, and a fallback would split one experiment across two attributes.
    """

    @pytest.mark.parametrize(
        "source,expected",
        [("@usr.id", "user-1"), ("@session_id", "session-1"), ("@trace_id", None)],
        ids=["usr_id", "session_id", "trace_id"],
    )
    def test_reads_only_the_named_subject(self, llmobs, tracer, source, expected):
        from ddtrace.contrib.internal.trace_utils_base import set_user
        from ddtrace.llmobs._utils import get_llmobs_trace_id

        with llmobs.workflow("agent", session_id="session-1"):
            with llmobs.llm(model_name=ORIGINAL) as span:
                set_user(tracer, "user-1")
                subject = resolve_subject(span, source)

        assert subject == (expected or get_llmobs_trace_id(span), source)

    @pytest.mark.parametrize("source", ["@usr.id", "@session_id", "subject_identifier"])
    def test_a_missing_subject_has_no_fallback(self, llmobs, source):
        with llmobs.llm(model_name=ORIGINAL) as span:
            assert resolve_subject(span, source) is None

    def test_subject_identifier_is_not_the_apm_user(self, llmobs, tracer):
        """Keying a subject_identifier experiment on the user would claim a split the user never asked for."""
        from ddtrace.contrib.internal.trace_utils_base import set_user

        with llmobs.llm(model_name=ORIGINAL) as span:
            set_user(tracer, "user-1")
            assert resolve_subject(span, "subject_identifier") is None

    def test_subject_identifier_set_with_annotation_context(self, llmobs):
        with llmobs.annotation_context(tags={"subject_identifier": "subject-1"}):
            with llmobs.llm(model_name=ORIGINAL) as span:
                assert resolve_subject(span, "subject_identifier") == ("subject-1", "subject_identifier")

    def test_subject_identifier_on_an_ancestor_is_not_used(self, llmobs):
        """The tag must be on the LLM call itself: that is the span whose evals join to the exposure."""
        with llmobs.workflow("agent") as workflow:
            llmobs.annotate(workflow, tags={"subject_identifier": "subject-1"})
            with llmobs.llm(model_name=ORIGINAL) as span:
                assert resolve_subject(span, "subject_identifier") is None

    @pytest.mark.parametrize(
        "subject_flag",
        [
            create_subject_flag(FLAG_KEY, ORIGINAL, "@usr.id", variation_type="JSON"),
            create_subject_flag(FLAG_KEY, "gpt-4o", "@trace_id"),
            create_subject_flag(FLAG_KEY, ORIGINAL, "@session.id"),
        ],
        ids=["not-a-string-flag", "another-model", "unknown-subject-type"],
    )
    def test_an_unusable_subject_flag_means_no_evaluation(self, captured, model_ab_enabled, llmobs, subject_flag):
        """The model flag is only evaluated once the subject flag names a known subject type for this model."""
        from ddtrace.internal.openfeature._native import process_ffe_configuration

        (model_flag,) = swap_flag(subject_type=None)
        process_ffe_configuration(create_config(model_flag, subject_flag))
        with mock.patch.object(resolve_module, "_evaluation_context", wraps=resolve_module._evaluation_context) as ctx:
            openai_chat(captured, model=ORIGINAL)

        assert captured.models == [ORIGINAL]
        assert model_flag_targeting_keys(ctx) == [], "the model flag was evaluated"

    def test_two_experiments_in_one_ml_app_can_use_different_subject_types(self, model_ab_enabled, llmobs, tracer):
        """The subject flag is targeted at the original model, like the experiment it belongs to."""
        from ddtrace.contrib.internal.trace_utils_base import set_user
        from ddtrace.internal.openfeature._native import process_ffe_configuration

        model_flag, subject_flag = create_model_ab_flag(
            FLAG_KEY, ORIGINAL, {VARIANT: REPLACEMENT}, subject_type="@usr.id"
        )
        other_model_flag, other_subject_flag = create_model_ab_flag(
            FLAG_KEY, "gpt-4o", {"v-4o": "gpt-4.1"}, subject_type="@session_id", allocation_key="allocation-4o"
        )
        # One flag of each kind per ML app, with an allocation per experiment.
        model_flag["variations"].update(other_model_flag["variations"])
        model_flag["allocations"] += other_model_flag["allocations"]
        other_subject_flag["allocations"][0]["key"] = "allocation-subject-4o"
        other_subject_flag["variations"]["subject"]["key"] = "subject-4o"
        other_subject_flag["allocations"][0]["splits"][0]["variationKey"] = "subject-4o"
        subject_flag["variations"]["subject-4o"] = other_subject_flag["variations"].pop("subject")
        subject_flag["allocations"] += other_subject_flag["allocations"]
        process_ffe_configuration(create_config(model_flag, subject_flag))
        with mock.patch.object(resolve_module, "_evaluation_context", wraps=resolve_module._evaluation_context) as ctx:
            with llmobs.workflow("agent", session_id="session-1"):
                set_user(tracer, "user-1")
                openai_chat(CapturedRequests(), model=ORIGINAL)
                openai_chat(CapturedRequests(), model="gpt-4o")

        assert model_flag_targeting_keys(ctx) == ["user-1", "session-1"]

    @pytest.mark.parametrize("source", ["@usr.id", "@session_id", "@trace_id", "subject_identifier"])
    def test_the_flag_picks_the_targeting_key(self, captured, model_ab_enabled, llmobs, tracer, source):
        from ddtrace.contrib.internal.trace_utils_base import set_user
        from ddtrace.llmobs._utils import get_llmobs_trace_id

        deliver(swap_flag(subject_type=source))
        with mock.patch.object(
            resolve_module, "_evaluation_context", wraps=resolve_module._evaluation_context
        ) as context:
            with llmobs.workflow("agent", session_id="session-1") as workflow:
                set_user(tracer, "user-1")
                with llmobs.annotation_context(tags={"subject_identifier": "subject-1"}):
                    openai_chat(captured, model=ORIGINAL)

        expected = {
            "@usr.id": "user-1",
            "@session_id": "session-1",
            "@trace_id": get_llmobs_trace_id(workflow),
            "subject_identifier": "subject-1",
        }
        assert model_flag_targeting_keys(context) == [expected[source]]
        assert captured.models == [REPLACEMENT]

    def test_one_user_gets_one_variant_across_two_sessions(self, captured, model_ab_enabled, llmobs, tracer):
        """The point of user-level targeting: a user's variant does not change between sessions."""
        deliver(swap_flag(replacement=REPLACEMENT, weights=None, subject_type="@usr.id"))
        sent = []
        for session in ("session-1", "session-2"):
            each = CapturedRequests()
            with llmobs.workflow("agent", session_id=session):
                from ddtrace.contrib.internal.trace_utils_base import set_user

                set_user(tracer, "user-1")
                openai_chat(each, model=ORIGINAL)
            sent.extend(each.models)

        assert sent == [REPLACEMENT, REPLACEMENT]

    def test_evals_carry_the_same_user_the_assignment_was_keyed_on(
        self, captured, model_ab_enabled, llmobs, tracer, test_spans
    ):
        """The backend turns subject_identifier into the eval's @usr.id, which must join to the exposure."""
        from ddtrace.contrib.internal.trace_utils_base import set_user

        deliver(swap_flag(subject_type="@usr.id"))
        with mock.patch.object(
            resolve_module, "_evaluation_context", wraps=resolve_module._evaluation_context
        ) as context:
            with tracer.trace("web.request"):
                set_user(tracer, "user-1")
                openai_chat(captured, model=ORIGINAL)

        (targeting_key,) = model_flag_targeting_keys(context)
        assert get_llmobs_tags(one_llm_span(test_spans))["subject_identifier"] == targeting_key == "user-1"

    @pytest.mark.parametrize("subject_type", ["@usr.id", "@session_id", "subject_identifier", None, "@session.id"])
    def test_no_subject_means_no_override_and_no_evaluation(
        self, captured, model_ab_enabled, llmobs, test_spans, subject_type
    ):
        """A flag keyed on a subject the call lacks, or naming none, must not evaluate: that logs an exposure."""
        deliver(swap_flag(subject_type=subject_type))
        with mock.patch.object(
            resolve_module, "_evaluation_context", wraps=resolve_module._evaluation_context
        ) as context:
            openai_chat(captured, model=ORIGINAL)

        assert captured.models == [ORIGINAL]
        assert model_flag_targeting_keys(context) == []
        assert_model_ab_fields(one_llm_span(test_spans), ELIGIBLE_FIELDS)


class TestAssignmentStability:
    """Starting or changing an experiment must not move a trace that is already running."""

    def test_assignment_is_evaluated_once_per_trace(self, captured, model_ab_enabled, llmobs):
        deliver(swap_flag())
        with mock.patch.object(
            resolve_module, "resolve_assignment", wraps=resolve_module.resolve_assignment
        ) as resolve:
            with llmobs.workflow("agent"):
                openai_chat(captured, model=ORIGINAL)
                openai_chat(captured, model=ORIGINAL)

        assert captured.models == [REPLACEMENT, REPLACEMENT]
        assert resolve.call_count == 1

    def test_llmobs_traces_under_one_request_are_assigned_separately(self, captured, model_ab_enabled, llmobs, tracer):
        """One web request can run many LLMObs traces, each for its own subject.

        Caching on the APM local root would hand every one of them the first trace's assignment,
        putting subjects in arms they were never allocated to.
        """
        deliver(swap_flag())
        with mock.patch.object(
            resolve_module, "resolve_assignment", wraps=resolve_module.resolve_assignment
        ) as resolve:
            with tracer.trace("web.request"):
                for session in ("session-1", "session-2"):
                    with llmobs.workflow("agent", session_id=session):
                        openai_chat(captured, model=ORIGINAL)

        assert resolve.call_count == 2

    def test_delivering_a_flag_mid_trace_does_not_reassign(self, captured, model_ab_enabled, llmobs):
        """A change made while a trace is in flight applies to the next trace, not this one."""
        with llmobs.workflow("agent"):
            openai_chat(captured, model=ORIGINAL)
            deliver(swap_flag())
            openai_chat(captured, model=ORIGINAL)

        assert captured.models == [ORIGINAL, ORIGINAL]

    def test_deleting_a_flag_mid_trace_does_not_reassign(self, captured, model_ab_enabled, llmobs):
        from ddtrace.internal.openfeature._config import _set_ffe_config

        deliver(swap_flag())
        with llmobs.workflow("agent"):
            openai_chat(captured, model=ORIGINAL)
            _set_ffe_config(None)
            openai_chat(captured, model=ORIGINAL)

        assert captured.models == [REPLACEMENT, REPLACEMENT]

    def test_a_session_id_appearing_mid_trace_does_not_reassign(self, captured, model_ab_enabled, llmobs):
        deliver(swap_flag())
        with llmobs.workflow("agent"):
            openai_chat(captured, model=ORIGINAL)
            with llmobs.workflow("sub-agent", session_id="session-late"):
                openai_chat(captured, model=ORIGINAL)

        assert captured.models == [REPLACEMENT, REPLACEMENT]

    def test_a_call_without_the_subject_is_not_given_another_calls_assignment(self, captured, model_ab_enabled, llmobs):
        """The cache is per trace, but every call must still carry the subject the flag is keyed on."""
        deliver(swap_flag(subject_type="subject_identifier"))
        with mock.patch.object(resolve_module, "_evaluation_context", wraps=resolve_module._evaluation_context) as ctx:
            with llmobs.workflow("agent"):
                with llmobs.annotation_context(tags={"subject_identifier": "subject-1"}):
                    openai_chat(captured, model=ORIGINAL)
                openai_chat(captured, model=ORIGINAL)

        assert captured.models == [REPLACEMENT, ORIGINAL]
        assert len(model_flag_targeting_keys(ctx)) == 1

    def test_different_subjects_in_one_trace_are_evaluated_separately(self, captured, model_ab_enabled, llmobs):
        deliver(swap_flag(subject_type="subject_identifier"))
        with mock.patch.object(resolve_module, "_evaluation_context", wraps=resolve_module._evaluation_context) as ctx:
            with llmobs.workflow("agent"):
                for subject_ in ("subject-1", "subject-2", "subject-1"):
                    with llmobs.annotation_context(tags={"subject_identifier": subject_}):
                        openai_chat(captured, model=ORIGINAL)

        assert model_flag_targeting_keys(ctx) == ["subject-1", "subject-2"]

    def test_a_subject_type_change_mid_trace_does_not_evaluate_new_subjects(self, captured, model_ab_enabled, llmobs):
        """A new subject under the old type must not be bucketed and exposed by a flag keyed on another type."""
        deliver(swap_flag(subject_type="subject_identifier"))
        with mock.patch.object(resolve_module, "_evaluation_context", wraps=resolve_module._evaluation_context) as ctx:
            with llmobs.workflow("agent"):
                with llmobs.annotation_context(tags={"subject_identifier": "subject-1"}):
                    openai_chat(captured, model=ORIGINAL)
                deliver(swap_flag(subject_type="@session_id"))
                with llmobs.annotation_context(tags={"subject_identifier": "subject-2"}):
                    openai_chat(captured, model=ORIGINAL)

        assert captured.models == [REPLACEMENT, ORIGINAL]
        assert len(model_flag_targeting_keys(ctx)) == 1

    def test_sibling_threads_sharing_a_trace_get_one_assignment(self, model_ab_enabled, llmobs):
        """A flag update between two threads' evaluations must not give one trace and subject two models."""
        first_evaluated, second_started = threading.Event(), threading.Event()
        real_resolve = resolve_module.resolve_assignment

        def slow_first_resolve(*args, **kwargs):
            result = real_resolve(*args, **kwargs)
            if not first_evaluated.is_set():
                first_evaluated.set()
                second_started.wait(timeout=2)
            return result

        sent = {}

        def call(name, workflow):
            # A thread the application started with the live workflow as its parent, for APM and LLMObs.
            llmobs._instance.tracer.context_provider.activate(workflow)
            llmobs._instance._llmobs_context_provider.activate(workflow)
            each = CapturedRequests()
            openai_chat(each, model=ORIGINAL)
            sent[name] = each.models

        deliver(swap_flag(replacement=REPLACEMENT))
        with mock.patch.object(resolve_module, "resolve_assignment", side_effect=slow_first_resolve):
            with llmobs.workflow("agent") as workflow:
                first = threading.Thread(target=call, args=("first", workflow))
                first.start()
                assert first_evaluated.wait(timeout=5)
                deliver(swap_flag(replacement="gpt-4.1"))
                second = threading.Thread(target=call, args=("second", workflow))
                second.start()
                second_started.set()
                first.join(timeout=10)
                second.join(timeout=10)

        assert sent == {"first": [REPLACEMENT], "second": [REPLACEMENT]}

    def test_two_ml_apps_in_one_trace_consult_their_own_flags(self, captured, model_ab_enabled, llmobs):
        """Caching on the model alone would let one ML app inherit another's assignment.

        Two ML apps sharing an original model is ordinary - a sub-agent under a different ml_app -
        and cross-assigning them puts one tenant's traffic into another's experiment.
        """
        from ddtrace.internal.openfeature._native import process_ffe_configuration

        process_ffe_configuration(
            create_config(
                *swap_flag(),
                *create_model_ab_flag(OTHER_FLAG_KEY, ORIGINAL, {"v-other": "gpt-4.1"}),
            )
        )
        with llmobs.workflow("agent"):
            openai_chat(captured, model=ORIGINAL)
            with llmobs.workflow("sub-agent", ml_app=OTHER_ML_APP):
                openai_chat(captured, model=ORIGINAL)

        assert captured.models == [REPLACEMENT, "gpt-4.1"]


# ---------------------------------------------------------------------------
# Which calls may be touched at all
# ---------------------------------------------------------------------------


class TestEligibility:
    """A call is eligible for model A/B only if we can reason about it.

    Eligibility is evaluated and tagged whether or not an experiment exists, because the UI needs to
    know which ML apps the one-click experience can be offered for before anyone clicks anything.
    """

    @staticmethod
    def _eligibility(span, kwargs, base_url="https://api.openai.com/v1"):
        """Call the predicate the way the integration does: the base URL comes off the span.

        ``BaseLLMIntegration.trace`` records it under ``REQUEST_BASE_URL`` when it starts the span,
        before the provider call is built, so nothing threads it down through the call site.
        """
        from ddtrace.llmobs._constants import REQUEST_BASE_URL

        if base_url is not None:
            span._set_ctx_item(REQUEST_BASE_URL, base_url)
        return check_eligibility(span, kwargs, "openai")

    @pytest.mark.parametrize(
        "base_url,expected",
        [
            ("https://api.openai.com/v1", True),
            # OpenAI's regional data residency endpoints.
            ("https://eu.api.openai.com/v1", True),
            ("https://EU.API.OPENAI.COM/v1", True),
            # Hosts that only look like OpenAI's API host.
            ("https://api.openai.com.example.com/v1", False),
            ("https://notapi.openai.com/v1", False),
            # Azure OpenAI routes by deployment. With none in the base URL, the SDK puts the body's model
            # in the URL, so the swap selects the deployment.
            ("https://test.openai.azure.com/openai", True),
            ("https://test.openai.azure.com/openai/", True),
            ("https://test.cognitiveservices.azure.com/openai/", True),
            # With a deployment in the base URL, a swapped model would be ignored but still recorded.
            ("https://test.openai.azure.com/openai/deployments/gpt-35/", False),
            ("https://test.openai.azure.com/openai/deployments/gpt-35", False),
            # Hosts that only look like Azure's, and gateways in front of it.
            ("https://test.openai.azure.com.example.com/openai", False),
            ("https://my-gateway.azure-api.net/openai", False),
            # Anthropic is not supported: the fallback reads OpenAI's error responses.
            ("https://api.anthropic.com", False),
            # An OpenAI-compatible endpoint is not enough: we cannot know which models a proxy
            # actually serves, so substituting one could break the call outright.
            ("http://localhost:4000", False),
            ("https://openrouter.ai/api/v1", False),
            ("https://my-vllm.internal/v1", False),
            (None, False),
        ],
        ids=lambda value: str(value),
    )
    def test_provider_is_judged_by_base_url(self, llmobs, base_url, expected):
        with llmobs.llm(model_name=ORIGINAL) as span:
            result = self._eligibility(span, {"model": ORIGINAL}, base_url=base_url)

        assert result.eligible is expected
        if not expected:
            assert result.reason

    def test_offline_experiment_runs_are_never_touched(self, llmobs):
        """An offline experiment controls its own models; swapping them would invalidate its results."""
        from ddtrace.llmobs._constants import EXPERIMENT_ID_KEY

        with llmobs.llm(model_name=ORIGINAL) as span:
            span._set_ctx_item(EXPERIMENT_ID_KEY, "experiment-1")
            result = self._eligibility(span, {"model": ORIGINAL})

        assert result.eligible is False
        assert result.reason == "offline_experiment"

    def test_calls_routed_to_another_organization_are_never_touched(
        self, captured, model_ab_enabled, llmobs, test_spans
    ):
        """Flags and exposures belong to the default organization, not the one the call is routed to."""
        deliver(swap_flag())
        with llmobs.routing_context(dd_api_key="other-org-key"):
            openai_chat(captured, model=ORIGINAL)

        assert captured.models == [ORIGINAL]
        assert_model_ab_fields(one_llm_span(test_spans), {})

    def test_offline_experiment_evaluators_are_never_touched(self, captured, model_ab_enabled, llmobs):
        """Evaluators, e.g. an LLM judge, run after the experiment span closes, in tasks and threads."""
        import asyncio

        from ddtrace.llmobs._experiment import Experiment
        from ddtrace.llmobs._utils import offline_experiment_evaluation

        assert all(
            getattr(getattr(Experiment, name), "__wrapped__", None)
            for name in ("_evaluate_record", "_run_summary_evaluators")
        ), "evaluator entry points must be marked as offline experiment work"
        deliver(swap_flag(subject_type="@trace_id"))

        @offline_experiment_evaluation
        async def judge():
            await asyncio.to_thread(openai_chat, captured, ORIGINAL)

        asyncio.run(judge())
        openai_chat(captured, model=ORIGINAL)

        assert captured.models == [ORIGINAL, REPLACEMENT], "the marker must not outlive the evaluation"

    def test_a_model_in_extra_body_makes_a_call_ineligible(self, captured, model_ab_enabled, llmobs, test_spans):
        """The SDK sends extra_body's model over ours, so a swap would record an exposure for a model never sent."""
        deliver(swap_flag())
        openai_chat(captured, model=ORIGINAL, extra_body={"model": ORIGINAL})

        assert captured.models == [ORIGINAL]
        assert_model_ab_fields(one_llm_span(test_spans), {})

    def test_missing_env_makes_a_call_ineligible(self, llmobs):
        """Feature Flags are scoped by environment; without DD_ENV there is nothing to resolve against."""
        with override_global_config({"env": None}):
            with llmobs.llm(model_name=ORIGINAL) as span:
                result = self._eligibility(span, {"model": ORIGINAL})

        assert result.eligible is False
        assert result.reason == "no_env"

    @pytest.mark.parametrize("model", [None, 123, "", "   "], ids=["missing", "not-a-string", "empty", "blank"])
    def test_a_call_without_a_usable_model_is_ineligible(self, llmobs, model):
        with llmobs.llm(model_name=ORIGINAL) as span:
            result = self._eligibility(span, {"model": model})

        assert result.eligible is False

    def test_eligible_calls_record_the_base_model_without_an_experiment(
        self, captured, model_ab_enabled, llmobs, test_spans
    ):
        openai_chat(captured, model=ORIGINAL)

        assert_model_ab_fields(one_llm_span(test_spans), ELIGIBLE_FIELDS)
        assert captured.models == [ORIGINAL]

    def test_ineligible_calls_record_no_model_ab_fields_and_are_never_overridden(
        self, captured, model_ab_enabled, llmobs, test_spans
    ):
        from ddtrace.llmobs._constants import EXPERIMENT_ID_KEY

        deliver(swap_flag())
        with llmobs.workflow("offline-run") as workflow:
            workflow._set_ctx_item(EXPERIMENT_ID_KEY, "experiment-1")
            openai_chat(captured, model=ORIGINAL)

        assert captured.models == [ORIGINAL]
        assert_model_ab_fields(one_llm_span(test_spans), {})


# ---------------------------------------------------------------------------
# Recovering when the assigned model cannot be used
# ---------------------------------------------------------------------------


class TestRetry:
    """A variant the account cannot use must not become an outage.

    Picking a model in the UI is one click, and the account may have no access to it, or it may
    reject a parameter the application already passes. Either way the feature has to put the
    original model back and let the call succeed; the alternative is every request in the treatment
    arm failing because of a misclick. OpenAI lists no complete set of error codes, so any error
    falls back unless it clearly has nothing to do with the model.
    """

    @pytest.mark.parametrize(
        "error",
        [
            ProviderError.model_not_found(REPLACEMENT),
            ProviderError.no_access(REPLACEMENT),
            ProviderError.unsupported_parameter("temperature"),
            ProviderError.unknown_rejection(),
            # Rate limits are per model, and a newer model is often the one overloaded.
            ProviderError.rate_limited(),
            ProviderError.server_error(),
            ProviderError.overloaded(),
        ],
        ids=["model-not-found", "no-access", "unsupported-parameter", "unknown-code", "429", "500", "503"],
    )
    def test_an_unusable_model_falls_back_to_the_original(self, model_ab_enabled, llmobs, test_spans, error):
        captured = CapturedRequests(fail_models={REPLACEMENT: error})
        deliver(swap_flag())

        result = openai_chat(captured, model=ORIGINAL, temperature=0.5)

        assert captured.models == [REPLACEMENT, ORIGINAL], "expected one retry with the original model"
        assert result is not None, "the application's call must still succeed"
        span = one_llm_span(test_spans)
        error_reason = _get_llmobs_data_metastruct(span)["_dd"].get(LLMOBS_STRUCT.AB_ERROR)
        assert error_reason, "a fallback must be recorded so the experiment can exclude the call"
        assert_model_ab_fields(span, {**ELIGIBLE_FIELDS, LLMOBS_STRUCT.AB_ERROR: error_reason})

    @pytest.mark.parametrize(
        "error",
        [
            ProviderError.invalid_api_key(),
            ProviderError.account_limit("insufficient_quota"),
            ProviderError.account_limit("credit_balance_exhausted"),
            ProviderError.account_limit("project_spend_limit_exceeded"),
            # The guide says billing errors may keep type "insufficient_quota" whatever their code.
            ProviderError.account_limit(None, error_type="insufficient_quota"),
            ProviderError.connection_failed(),
        ],
        ids=["401", "insufficient-quota", "credit-exhausted", "spend-limit", "quota-type-only", "connection-failed"],
    )
    def test_errors_unrelated_to_the_model_are_not_retried(self, model_ab_enabled, llmobs, test_spans, error):
        """The original model would fail the same way, or a timed-out request may already be billed."""
        import openai

        captured = CapturedRequests(fail_models={REPLACEMENT: error})
        deliver(swap_flag())

        with pytest.raises(openai.OpenAIError):
            openai_chat(captured, model=ORIGINAL)

        assert captured.models == [REPLACEMENT]
        assert_model_ab_fields(one_llm_span(test_spans), ELIGIBLE_FIELDS)

    def test_the_fallback_resends_arguments_passed_as_iterators(self, model_ab_enabled, llmobs):
        """A generator of tools would be empty on the second send."""
        tool = {"type": "function", "function": {"name": "lookup", "parameters": {"type": "object"}}}
        captured = CapturedRequests(fail_models={REPLACEMENT: ProviderError.model_not_found(REPLACEMENT)})
        deliver(swap_flag())

        openai_chat(captured, model=ORIGINAL, tools=(t for t in [tool]))

        assert captured.models == [REPLACEMENT, ORIGINAL]
        assert [body["tools"] for _, body in captured.requests] == [[tool], [tool]]

    @pytest.mark.parametrize("container", [list, tuple])
    def test_the_fallback_resends_iterators_nested_in_messages(self, model_ab_enabled, llmobs, container):
        """An assistant message's tool_calls may be a generator; the SDK consumes it building the first request."""
        from tests.llmobs._model_ab_utils import _openai_client

        tool_call = {"id": "call-1", "type": "function", "function": {"name": "lookup", "arguments": "{}"}}
        messages = container(
            [
                {"role": "user", "content": "Hello"},
                {"role": "assistant", "tool_calls": (c for c in [tool_call])},
                {"role": "tool", "tool_call_id": "call-1", "content": "42"},
            ]
        )
        captured = CapturedRequests(fail_models={REPLACEMENT: ProviderError.model_not_found(REPLACEMENT)})
        deliver(swap_flag())

        _openai_client(captured, max_retries=0).chat.completions.create(model=ORIGINAL, messages=messages)

        assert captured.models == [REPLACEMENT, ORIGINAL]
        assert [body["messages"][1]["tool_calls"] for _, body in captured.requests] == [[tool_call], [tool_call]]

    def test_the_retry_happens_at_most_once(self, model_ab_enabled, llmobs):
        """If the original fails too, the application sees that error - not a retry storm."""
        import openai

        captured = CapturedRequests(
            fail_models={
                REPLACEMENT: ProviderError.model_not_found(REPLACEMENT),
                ORIGINAL: ProviderError.server_error(),
            }
        )
        deliver(swap_flag())

        with pytest.raises(openai.APIStatusError):
            openai_chat(captured, model=ORIGINAL)

        assert captured.models == [REPLACEMENT, ORIGINAL]

    @pytest.mark.parametrize(
        "fail_models,expected",
        [
            # The SDK retries the variant's 429 itself; only once those run out does it fall back, and
            # the original model then gets the SDK's retries of its own.
            (
                {REPLACEMENT: ProviderError.rate_limited(), ORIGINAL: ProviderError.server_error()},
                [REPLACEMENT] * 3 + [ORIGINAL] * 3,
            ),
            # The variant's 404 is not an SDK retry, so it surfaces at once; the fallback is then an
            # ordinary second call that gets the SDK's own retries on its 500.
            (
                {REPLACEMENT: ProviderError.model_not_found(REPLACEMENT), ORIGINAL: ProviderError.server_error()},
                [REPLACEMENT] + [ORIGINAL] * 3,
            ),
        ],
        ids=["429-after-sdk-retries", "fallback-gets-its-own-sdk-retries"],
    )
    def test_the_fallback_composes_with_the_sdks_own_retries(self, model_ab_enabled, llmobs, fail_models, expected):
        """Falling back must look like two ordinary calls, each with the SDK's default retries.

        Our layer wraps the whole SDK call, retries included, so it neither bypasses nor doubles
        them: the worst case is [variant x3, original x3], never the SDK's retries nested in ours.
        """
        import openai
        from openai import _base_client

        captured = CapturedRequests(fail_models=fail_models)
        deliver(swap_flag())

        with mock.patch.object(_base_client.BaseClient, "_calculate_retry_timeout", return_value=0):
            with pytest.raises(openai.APIStatusError):
                openai_chat(captured, model=ORIGINAL, max_retries=2)

        assert captured.models == expected

    @pytest.mark.asyncio
    async def test_the_async_path_also_falls_back(self, model_ab_enabled, llmobs, test_spans, llmobs_events):
        captured = CapturedRequests(fail_models={REPLACEMENT: ProviderError.model_not_found(REPLACEMENT)})
        deliver(swap_flag(allocation_key=f"experiment-{EXPERIMENT_ID}"))

        await openai_chat_async(captured, model=ORIGINAL)

        assert captured.models == [REPLACEMENT, ORIGINAL]
        span = one_llm_span(test_spans)
        assert_model_ab_fields(span, {**EXPERIMENT_FIELDS, LLMOBS_STRUCT.AB_ERROR: "model_not_found"})
        (event,) = llmobs_events
        assert event["_dd"]["ab_base_model"] == ORIGINAL
        assert event["_dd"]["ab_experiment_id"] == EXPERIMENT_ID
        assert event["_dd"]["ab_error"] == "model_not_found"
        assert not any(tag.startswith("_dd.ab_") for tag in event["tags"])


# ---------------------------------------------------------------------------
# Which (original, replacement) pair an override is
# ---------------------------------------------------------------------------


class TestOverrideIdentity:
    """An override is the pair (original model, replacement), matched exactly."""

    def test_changing_the_original_model_in_code_stops_the_override(self, captured, model_ab_enabled, llmobs):
        """The user edited their code; the experiment they configured no longer describes this call."""
        deliver(swap_flag(original=ORIGINAL))
        openai_chat(captured, model="gpt-4o")

        assert captured.models == ["gpt-4o"]

    @pytest.mark.parametrize(
        "requested,overridden",
        [
            ("gpt-4o", True),
            ("gpt-4o-2024-08-06", False),
            ("gpt-4o-mini", False),
            ("gpt-4", False),
        ],
    )
    def test_model_names_match_exactly(self, captured, model_ab_enabled, llmobs, requested, overridden):
        """No alias or snapshot normalisation: a pinned snapshot is a different model to the user.

        Targeting is exact equality, so a near-miss like gpt-4o-mini or a pinned gpt-4o-2024-08-06
        must fall outside an allocation written for gpt-4o rather than being swept into it.
        """
        deliver(swap_flag(original="gpt-4o", replacement=REPLACEMENT))
        openai_chat(captured, model=requested)

        assert captured.models == [REPLACEMENT if overridden else requested]

    def test_flag_keys_do_not_collide_across_ml_apps(self):
        """Two ML apps must never share a flag key, or one tenant lands in another's experiment.

        Sanitising characters away is how that happens: "my app", "my/app" and "my_app" all become
        the same key under a naive substitution.
        """
        keys = {name: flag_key_for_ml_app(name) for name in ("my app", "my/app", "my:app", "my_app")}
        assert len(set(keys.values())) == len(keys), "flag keys collide: %s" % keys

    @pytest.mark.parametrize("ml_app", ["", "   ", None], ids=["empty", "blank", "none"])
    def test_an_ml_app_without_a_name_gets_no_override(self, captured, model_ab_enabled, llmobs, ml_app):
        """A blank name would resolve to one shared key that every unnamed app lands in."""
        with override_global_config({"_llmobs_ml_app": ml_app}):
            deliver(swap_flag())
            openai_chat(captured, model=ORIGINAL)

        assert captured.models == [ORIGINAL]


# ---------------------------------------------------------------------------
# Never break the application
# ---------------------------------------------------------------------------


def flag_with_variant_value(value):
    """A targeting flag, with its subject flag, whose variant carries an arbitrary (possibly malformed) value."""
    flags = swap_flag()
    flags[0]["variations"][VARIANT]["value"] = value
    return flags


class TestSafety:
    """Whatever the flag says, the application's call has to go through.

    These are the paths a misconfiguration takes. None of them may surface to the caller, and none
    may leave the request in a state the provider rejects.
    """

    def test_only_the_model_changes(self, captured, model_ab_enabled, llmobs):
        """Every other inference parameter must survive untouched.

        This is the property the whole safety story rests on: an override that also dropped or
        rewrote a parameter would change the application's behaviour in ways nobody asked for.
        """
        deliver(swap_flag())
        kwargs = {"temperature": 0.5, "top_p": 0.9, "max_tokens": 32, "user": "ddtrace-test"}
        openai_chat(captured, model=ORIGINAL, **kwargs)

        _, body = captured.requests[0]
        assert body["model"] == REPLACEMENT
        for key, value in kwargs.items():
            assert body[key] == value, "%s was altered" % key

    @pytest.mark.parametrize(
        "value",
        [
            {"model": 123},
            {"model": ""},
            {"model": "   "},
            {"model": None},
            {"model": ["gpt-4o"]},
            {"not-a-model-key": "gpt-4o"},
            "gpt-4o",
            ["gpt-4o"],
            None,
            42,
        ],
        ids=[
            "model-not-a-string",
            "model-empty",
            "model-blank",
            "model-null",
            "model-a-list",
            "wrong-key",
            "value-a-string",
            "value-a-list",
            "value-null",
            "value-a-number",
        ],
    )
    def test_malformed_flag_values_never_reach_the_provider(
        self, captured, model_ab_enabled, llmobs, test_spans, value
    ):
        """A malformed variant is not an instruction.

        A whitespace-only model passes a naive truthiness check and is sent verbatim, which is a 400
        on every call in the treatment arm - an outage produced by one click in the UI.
        """
        deliver(flag_with_variant_value(value))

        openai_chat(captured, model=ORIGINAL)

        assert captured.models == [ORIGINAL]
        assert_model_ab_fields(one_llm_span(test_spans), ELIGIBLE_FIELDS)

    def test_a_flag_evaluation_that_raises_does_not_reach_the_caller(self, captured, model_ab_enabled, llmobs):
        deliver(swap_flag())
        with mock.patch.object(resolve_module, "resolve_assignment", side_effect=RuntimeError("boom")) as resolve:
            result = openai_chat(captured, model=ORIGINAL)

        # Without this the test passes just as happily when resolution is never reached at all.
        resolve.assert_called()
        assert result is not None
        assert captured.models == [ORIGINAL]

    def test_enabling_llmobs_survives_a_provider_that_cannot_register(self, llmobs_span_writer):
        """Turning the feature on must never break application startup."""
        from ddtrace.llmobs import LLMObs

        with override_global_config({"_llmobs_model_ab_enabled": True, "_llmobs_ml_app": ML_APP}):
            with mock.patch(
                "ddtrace.internal.openfeature._provider.DataDogProvider.__init__",
                side_effect=RuntimeError("provider exploded"),
            ):
                LLMObs.enable(_tracer=None, agentless_enabled=False)
                LLMObs.disable()

    def test_an_assignment_applies_under_ddtrace_run_with_module_cloning(self, ddtrace_run_python_code_in_subprocess):
        """ddtrace-run enables LLMObs before module cloning drops what preload imported.

        A provider bound in an openfeature copy that cloning later drops is invisible to a fresh import,
        so every evaluation would find no provider and leave the model alone - while spans stay tagged
        eligible, offering an experiment that silently does nothing.
        """
        import textwrap

        program = textwrap.dedent(
            """
            from ddtrace.internal.openfeature._native import process_ffe_configuration
            from ddtrace.llmobs import LLMObs
            from ddtrace.llmobs._constants import REQUEST_BASE_URL
            from ddtrace.llmobs._model_ab import resolve
            from tests.openfeature.config_helpers import create_config
            from tests.llmobs._model_ab_utils import create_model_ab_flag

            flag = create_model_ab_flag("__llmobs__.model.ddtrace-run-app", "gpt-3.5-turbo", {"v": "gpt-4o-mini"})
            process_ffe_configuration(create_config(*flag))
            with LLMObs.llm(model_name="gpt-3.5-turbo") as span:
                span._set_ctx_item(REQUEST_BASE_URL, "https://api.openai.com/v1")
                assignment = resolve.resolve_assignment(span, "gpt-3.5-turbo")
            print(assignment.model if assignment else None)
            """
        )
        env = {
            **os.environ,
            "DD_LLMOBS_ENABLED": "1",
            "DD_LLMOBS_ML_APP": "ddtrace-run-app",
            "DD_LLMOBS_AGENTLESS_ENABLED": "0",
            "DD_ENV": "staging",
            "DD_UNLOAD_MODULES_FROM_SITECUSTOMIZE": "1",
            # Remote Config delivery needs no network; the flag configuration is loaded directly.
            "DD_FEATURE_FLAGS_CONFIGURATION_SOURCE": "remote_config",
        }
        out, err, status, _ = ddtrace_run_python_code_in_subprocess(program, env=env)

        assert status == 0, err.decode()
        assert out.decode().strip().splitlines()[-1] == "gpt-4o-mini", (out.decode(), err.decode())

    def test_no_provider_starts_without_dd_env(self, model_ab_enabled):
        """Without DD_ENV every call is ineligible, so a provider would poll configuration for nothing."""
        with (
            override_global_config({"env": None, "_llmobs_agentless_enabled": False}),
            mock.patch.object(resolve_module, "_provider", None),
            mock.patch.object(resolve_module, "_flags_can_load", return_value=True),
            mock.patch("ddtrace.internal.feature_flags.set_domain_provider") as set_domain_provider,
        ):
            resolve_module.start()

        set_domain_provider.assert_not_called()

    def test_remote_config_enabling_llmobs_later_starts_model_ab(self, model_ab_enabled):
        """LLMObs off at startup and enabled by Remote Config later must still run model A/B.

        Product start() reconciles too, before module cloning, and must not start it then.
        """
        from ddtrace.llmobs import LLMObs
        from ddtrace.llmobs import _llmobs as llmobs_module

        LLMObs.disable()
        with (
            override_global_config(
                {
                    "_llmobs_enabled": False,
                    "_llmobs_ml_app": "rc-app",
                    "_remote_config_enabled": True,
                    "env": "staging",
                    "_llmobs_agentless_enabled": False,
                }
            ),
            mock.patch.object(resolve_module, "_flags_can_load", return_value=True),
            mock.patch.object(llmobs_module, "start_model_ab") as start,
            mock.patch.object(LLMObs, "_model_ab_preloaded", False),
        ):
            from ddtrace import config as dd_config

            dd_config._llmobs_enabled = True
            LLMObs._reconcile_enabled()  # product start(), before post_preload
            assert start.call_count == 0
            LLMObs.disable()
            dd_config._llmobs_enabled = False
            LLMObs._start_model_ab()  # post_preload, with LLMObs off
            dd_config._llmobs_enabled = True
            LLMObs._reconcile_enabled()  # Remote Config enables LLMObs
            LLMObs.disable()

        start.assert_called_once()

    def test_remote_config_enabling_llmobs_during_preload_starts_model_ab(self, model_ab_enabled):
        """A Remote Config enable that lands while post_preload imports openfeature must still start model A/B."""
        import threading

        from ddtrace.llmobs import LLMObs
        from ddtrace.llmobs import _llmobs as llmobs_module

        LLMObs.disable()
        enabler = threading.Thread(target=LLMObs._reconcile_enabled)

        def can_start_while_remote_config_enables():
            # Runs inside post_preload's window, after it saw LLMObs disabled and before it marks the preload.
            enabler.start()
            enabler.join(0.5)
            return True

        with (
            override_global_config(
                {
                    "_llmobs_enabled": True,
                    "_llmobs_ml_app": "rc-app",
                    "_remote_config_enabled": True,
                    "env": "staging",
                    "_llmobs_agentless_enabled": False,
                }
            ),
            mock.patch.object(resolve_module, "can_start", side_effect=can_start_while_remote_config_enables),
            mock.patch.object(llmobs_module, "start_model_ab") as start,
            mock.patch.object(LLMObs, "_model_ab_preloaded", False),
        ):
            LLMObs._start_model_ab()  # post_preload, with LLMObs still off
            enabler.join(5)
            assert not enabler.is_alive()
            LLMObs.disable()

        start.assert_called_once()

    def test_a_forked_child_can_still_make_a_call(self):
        """Under a pre-fork server, a lock held across fork() leaves children stuck forever.

        This path is written never to raise, which is exactly why a deadlock in it would present as
        every LLM call hanging rather than as an error - so the test is a timeout, not an exception.
        """
        import subprocess
        import sys
        import textwrap

        program = textwrap.dedent(
            """
            import os, sys
            from ddtrace.llmobs import LLMObs
            from ddtrace.llmobs._model_ab import resolve
            from ddtrace.llmobs._model_ab import resolve_assignment

            LLMObs.enable(ml_app="fork-test", agentless_enabled=False)
            # Without a provider the child below has no lock to inherit, and the test proves nothing.
            assert resolve._provider is not None, "model A/B provider did not start"
            pid = os.fork()
            if pid == 0:
                # The child must not block in the evaluation path it inherited.
                with LLMObs.llm(model_name="gpt-3.5-turbo") as span:
                    resolve_assignment(span, "gpt-3.5-turbo")
                os._exit(0)
            _, status = os.waitpid(pid, 0)
            sys.exit(os.waitstatus_to_exitcode(status))
            """
        )
        env = {
            **os.environ,
            "DD_LLMOBS_MODEL_AB_ENABLED": "true",
            "DD_ENV": "staging",
            "DD_FEATURE_FLAGS_CONFIGURATION_SOURCE": "remote_config",
        }
        result = subprocess.run([sys.executable, "-c", program], timeout=60, capture_output=True, env=env)

        assert result.returncode == 0, result.stderr.decode()

    def test_a_chaotic_flag_service_breaks_nothing(self, model_ab_enabled, llmobs):
        """One trace, three ways for flags to be wrong, and the application notices none of them.

        This is the closest thing to a direct proof of "a misclick cannot break your application".
        """
        from ddtrace.internal.openfeature._native import process_ffe_configuration

        process_ffe_configuration(
            create_config(
                *create_model_ab_flag("__llmobs__.model.unused-app", ORIGINAL, {VARIANT: REPLACEMENT}),
                *flag_with_variant_value({"model": "   "}),
            )
        )
        captured = CapturedRequests()
        with llmobs.workflow("agent"):
            openai_chat(captured, model=ORIGINAL)
            with mock.patch.object(resolve_module, "resolve_assignment", side_effect=RuntimeError("boom")):
                openai_chat(captured, model=ORIGINAL)
            openai_chat(captured, model="gpt-4o")

        assert all(isinstance(model, str) and model.strip() for model in captured.models)
        assert len(captured.models) == 3


# ---------------------------------------------------------------------------
# Running alongside everything else
# ---------------------------------------------------------------------------


class TestIsolationAndConcurrency:
    def test_the_applications_own_feature_flag_provider_is_left_alone(self, captured, model_ab_enabled, llmobs):
        """We read from our own OpenFeature domain and must not disturb the default one.

        An application using OpenFeature itself keeps its own default provider; registering ours on
        top of it would change how the application's unrelated flags resolve.
        """
        from openfeature import api
        from openfeature.provider.in_memory_provider import InMemoryFlag
        from openfeature.provider.in_memory_provider import InMemoryProvider

        app_provider = InMemoryProvider(
            {FLAG_KEY: InMemoryFlag(default_variant="app", variants={"app": {"model": "application-choice"}})}
        )
        api.set_provider(app_provider)

        deliver(swap_flag())
        openai_chat(captured, model=ORIGINAL)

        assert captured.models == [REPLACEMENT], "we must resolve from our own domain, not the app's"
        assert api.get_provider_metadata().name == app_provider.get_metadata().name

    def test_the_provider_is_registered_once_not_per_call(self, captured, model_ab_enabled, llmobs):
        from openfeature import api

        deliver(swap_flag())
        with mock.patch.object(api, "set_provider", wraps=api.set_provider) as set_provider:
            for _ in range(5):
                openai_chat(captured, model=ORIGINAL)

        assert set_provider.call_count <= 1

    def test_concurrent_calls_agree_with_the_serial_result(self, model_ab_enabled, llmobs):
        """Assignments must not depend on timing or on what another thread is doing.

        The oracle is the feature's own serial behaviour: resolve each subject one at a time, then
        resolve them all at once behind a barrier and require the same answer. That avoids asserting
        which variant any subject lands in, which is the evaluator's business, not this test's.
        """
        deliver(
            create_model_ab_flag(
                FLAG_KEY,
                ORIGINAL,
                {"control": None, VARIANT: REPLACEMENT},
                weights={"control": 50, VARIANT: 50},
                subject_type="@session_id",
            )
        )
        subjects = ["subject-%d" % index for index in range(16)]

        oracle = {}
        for subject in subjects:
            captured = CapturedRequests()
            with llmobs.workflow("agent", session_id=subject):
                openai_chat(captured, model=ORIGINAL)
            oracle[subject] = captured.models[0]

        barrier = threading.Barrier(len(subjects))
        observed = {}

        def run(subject):
            captured = CapturedRequests()
            barrier.wait(timeout=30)
            with llmobs.workflow("agent", session_id=subject):
                openai_chat(captured, model=ORIGINAL)
            observed[subject] = captured.models[0]

        threads = [threading.Thread(target=run, args=(subject,)) for subject in subjects]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)

        assert observed == oracle
        assert set(oracle.values()) == {ORIGINAL, REPLACEMENT}, "a 50/50 split should reach both arms"

    @pytest.mark.asyncio
    async def test_interleaved_async_calls_do_not_cross_assign(self, model_ab_enabled, llmobs):
        """Catches an assignment cached on the wrong span or leaking between tasks."""
        deliver(swap_flag())
        captures = [CapturedRequests() for _ in range(8)]

        async def run(captured, index):
            with llmobs.workflow("agent", session_id="subject-%d" % index):
                await openai_chat_async(captured, model=ORIGINAL)

        await asyncio.gather(*(run(captured, index) for index, captured in enumerate(captures)))

        assert [captured.models for captured in captures] == [[REPLACEMENT]] * len(captures)

    def test_an_assignment_does_not_spill_onto_a_sibling_call(self, captured, model_ab_enabled, llmobs, test_spans):
        """The per-trace cache is keyed on the model, so a sibling call for another model is left alone."""
        deliver(swap_flag())
        with llmobs.workflow("agent"):
            openai_chat(captured, model=ORIGINAL)
            openai_chat(captured, model="gpt-4o")

        assert captured.models == [REPLACEMENT, "gpt-4o"]
        spans = llm_spans(test_spans)
        assert len(spans) == 2
        assert_model_ab_fields(spans[0], ELIGIBLE_FIELDS)
        assert_model_ab_fields(spans[1], {LLMOBS_STRUCT.AB_BASE_MODEL: "gpt-4o"})
