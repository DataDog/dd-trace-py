from types import SimpleNamespace

import azure.functions as azure_functions
import pytest

from ddtrace.contrib.internal.azure_functions.patch import get_version
from ddtrace.contrib.internal.azure_functions.patch import patch
from ddtrace.contrib.internal.azure_functions.shared import wrap_event_hubs_trigger
from ddtrace.contrib.internal.azure_functions.shared import wrap_http_trigger
from ddtrace.contrib.internal.azure_functions.shared import wrap_service_bus_trigger
from ddtrace.internal.constants import MESSAGING_BATCH_COUNT
from ddtrace.internal.constants import MESSAGING_MESSAGE_ID


try:
    from ddtrace.contrib.internal.azure_functions.patch import unpatch
except ImportError:
    unpatch = None
from tests.contrib.patch import PatchTestCase
from tests.utils import override_config


class TestAzureFunctionsPatch(PatchTestCase.Base):
    __integration_name__ = "azure_functions"
    __module_name__ = "azure.functions"
    __patch_func__ = patch
    __unpatch_func__ = unpatch
    __get_version__ = get_version

    def assert_module_patched(self, azure_functions):
        self.assert_wrapped(azure_functions.FunctionApp.get_functions)

    def assert_not_module_patched(self, azure_functions):
        self.assert_not_wrapped(azure_functions.FunctionApp.get_functions)

    def assert_not_module_double_patched(self, azure_functions):
        self.assert_not_double_wrapped(azure_functions.FunctionApp.get_functions)


@pytest.mark.parametrize("returned", ["hello", b"hello", {"a": 1}, None, 0])
def test_http_trigger_returns_what_the_function_returns(test_spans, returned):
    """A function can return a value that is not an HttpResponse; tracing must neither raise nor mark an error."""
    request = SimpleNamespace(method="GET", url="http://localhost/api/x", headers={}, get_body=lambda: b"")

    assert wrap_http_trigger(lambda req: returned, "fn", "req")(req=request) == returned

    (span,) = test_spans.get_spans()
    assert span.error == 0
    assert span.resource == "GET /api/x"
    assert span.get_tag("http.status_code") is None


@pytest.mark.parametrize(
    "wrap,trigger_details",
    [
        (wrap_service_bus_trigger, {"queueName": "q"}),
        (wrap_event_hubs_trigger, {"eventHubName": "h"}),
    ],
)
def test_message_trigger_with_empty_batch_runs_the_function(test_spans, wrap, trigger_details):
    details = {**trigger_details, "cardinality": azure_functions.Cardinality.MANY}

    assert wrap(lambda msg: "ran", "fn", "msg", details)(msg=[]) == "ran"

    (span,) = test_spans.get_spans()
    assert span.error == 0
    assert span.get_tag("aas.function.name") == "fn"  # codespell:ignore
    assert span.get_tag("messaging.operation") == "receive"


class ServiceBusMessageWithoutProperties(azure_functions.ServiceBusMessage):
    """A message as in azure.functions 1.10, which has user_properties but no application_properties."""

    message_id = "id-1"
    metadata: dict[str, str] = {}

    def __init__(self) -> None:
        pass

    @property
    def application_properties(self) -> dict[str, str]:
        raise AttributeError("application_properties")


# In azure.functions 1.10 the public class is abstract.
ServiceBusMessageWithoutProperties.__abstractmethods__ = frozenset()


@pytest.mark.parametrize("cardinality", [azure_functions.Cardinality.ONE, azure_functions.Cardinality.MANY])
def test_service_bus_trigger_without_distributed_tracing(test_spans, cardinality):
    message = ServiceBusMessageWithoutProperties()
    many = cardinality == azure_functions.Cardinality.MANY
    details = {"queueName": "q", "cardinality": cardinality}

    with override_config("azure_functions", {"distributed_tracing": False}):
        handler = wrap_service_bus_trigger(lambda msg: "ran", "fn", "msg", details)
        assert handler(msg=[message, message] if many else message) == "ran"

    (span,) = test_spans.get_spans()
    assert span.error == 0
    assert span.get_tag(MESSAGING_MESSAGE_ID) == (None if many else "id-1")
    assert span.get_tag(MESSAGING_BATCH_COUNT) == ("2" if many else None)
