from concurrent.futures import ThreadPoolExecutor
from threading import Event
from threading import current_thread

from openfeature import api
import pytest

from ddtrace.internal.openfeature._config import _set_ffe_config
from ddtrace.internal.openfeature._native import process_ffe_configuration
from ddtrace.internal.openfeature._provider import DataDogProvider
from ddtrace.internal.openfeature._provider import set_domain_provider
from ddtrace.internal.openfeature.writer import get_exposure_writer
from ddtrace.internal.service import ServiceStatus
from tests.openfeature.config_helpers import create_config
from tests.openfeature.config_helpers import create_string_flag
from tests.openfeature.conftest import set_openfeature_provider
from tests.openfeature.conftest import use_configuration_source


DOMAIN = "test-domain"


@pytest.fixture(autouse=True)
def _domain_provider_env(monkeypatch):
    api.clear_providers()
    _set_ffe_config(None)
    use_configuration_source(
        monkeypatch,
        DD_FEATURE_FLAGS_ENABLED="true",
        DD_FEATURE_FLAGS_CONFIGURATION_SOURCE="remote_config",
    )
    yield
    api.clear_providers()
    _set_ffe_config(None)


def _deliver_flag():
    assert process_ffe_configuration(create_config(create_string_flag("greeting", "managed")))


def test_reregistering_domain_reuses_provider_and_recovers_after_clear():
    _deliver_flag()
    set_domain_provider(DOMAIN)
    provider = api.get_client(DOMAIN).provider
    writer = get_exposure_writer()
    assert writer.status == ServiceStatus.RUNNING

    set_domain_provider(DOMAIN)
    assert api.get_client(DOMAIN).provider is provider
    assert get_exposure_writer() is writer
    assert writer.status == ServiceStatus.RUNNING
    assert api.get_client(DOMAIN).get_string_value("greeting", "fallback") == "managed"

    api.clear_providers()
    set_domain_provider(DOMAIN)
    assert api.get_client(DOMAIN).provider is not provider
    assert api.get_client(DOMAIN).get_string_value("greeting", "fallback") == "managed"
    assert get_exposure_writer().status == ServiceStatus.RUNNING


def test_preserves_application_default_provider():
    _deliver_flag()
    default_provider = DataDogProvider(initialization_timeout=0)
    set_openfeature_provider(default_provider)

    set_domain_provider(DOMAIN)
    assert api.get_client().provider is default_provider
    assert api.get_client(DOMAIN).provider is not default_provider
    assert api.get_client(DOMAIN).get_string_value("greeting", "fallback") == "managed"


def test_concurrent_registration_reuses_single_provider():
    _deliver_flag()

    def register(_):
        set_domain_provider(DOMAIN)
        return api.get_client(DOMAIN).provider

    with ThreadPoolExecutor(max_workers=8) as pool:
        providers = list(pool.map(register, range(8)))

    assert len({id(p) for p in providers}) == 1
    assert get_exposure_writer().status == ServiceStatus.RUNNING


def test_pending_background_initialization_is_completed_when_config_arrives(monkeypatch):
    if not hasattr(api, "set_provider_and_wait"):
        pytest.skip("requires asynchronous provider initialization (openfeature-sdk >= 0.10)")

    caller = current_thread()
    entered, resume, finished = Event(), Event(), Event()
    original_init = DataDogProvider.initialize

    def delayed_init(provider, context):
        if current_thread() is not caller:
            entered.set()
            assert resume.wait(5)
            try:
                return original_init(provider, context)
            finally:
                finished.set()
        return original_init(provider, context)

    monkeypatch.setattr(DataDogProvider, "initialize", delayed_init)
    set_domain_provider(DOMAIN)
    try:
        assert entered.wait(5)
        provider = api.get_client(DOMAIN).provider
        _deliver_flag()
        set_domain_provider(DOMAIN)
        assert api.get_client(DOMAIN).provider is provider
        assert api.get_client(DOMAIN).get_string_value("greeting", "fallback") == "managed"
    finally:
        resume.set()
        assert finished.wait(5)
    assert get_exposure_writer().status == ServiceStatus.RUNNING
