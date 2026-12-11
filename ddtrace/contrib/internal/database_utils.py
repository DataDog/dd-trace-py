from ddtrace.internal import core
from ddtrace.internal.core.events.database import DatabaseIntegrationConfigEvent
from ddtrace.internal.settings.integration import IntegrationConfig


def configure_database(integration_config: IntegrationConfig) -> None:
    """Publish the integration's query adapter, if it declares one, to any listening consumer."""
    adapter = integration_config.get("_query_adapter")
    if adapter is not None and core.has_listeners(DatabaseIntegrationConfigEvent.event_name):
        core.dispatch_event(DatabaseIntegrationConfigEvent(integration_config.integration_name, adapter))
