"""Utilities for Google Cloud Pub/Sub instrumentation."""

import re
from typing import Optional

from ddtrace.internal.settings._config import _get_config
from ddtrace.internal.settings._config import config
from ddtrace.internal.utils.deprecations import DDTraceDeprecationWarning
from ddtrace.internal.utils.deprecations import deprecate
from ddtrace.internal.utils.formats import asbool


_DEPRECATED_SPAN_LINKS_ENV = "DD_GOOGLE_CLOUD_PUBSUB_PROPAGATION_AS_SPAN_LINKS"


def _propagation_as_span_links_enabled() -> bool:
    if "google_cloud_pubsub" in config._propagation_as_span_links:
        return True
    legacy_value = _get_config(_DEPRECATED_SPAN_LINKS_ENV, default=None)
    if legacy_value is None:
        return False

    deprecate(
        f"{_DEPRECATED_SPAN_LINKS_ENV} is deprecated",
        message="Use DD_TRACE_PROPAGATION_AS_SPAN_LINKS with a comma-separated list of "
        "integration names (e.g. 'google_cloud_pubsub,kafka') instead.",
        removal_version="5.0.0",
        category=DDTraceDeprecationWarning,
    )
    return asbool(legacy_value)


def ensure_config_registered() -> None:
    """Register the google_cloud_pubsub integration config if not already present.

    Called from both patch.py (pull subscriptions) and trace_handlers.py (push subscriptions)
    so the config is available regardless of whether google-cloud-pubsub is installed.
    """
    if "google_cloud_pubsub" in config._integration_configs:
        return
    config._add(  # type: ignore[no-untyped-call]
        "google_cloud_pubsub",
        dict(
            distributed_tracing_enabled=asbool(_get_config("DD_GOOGLE_CLOUD_PUBSUB_PROPAGATION_ENABLED", default=True)),
            propagation_as_span_links=_propagation_as_span_links_enabled(),
        ),
    )


def parse_resource_path(path: object) -> tuple[str, str]:
    """Parse a GCP resource path into (project_id, resource_id)."""
    if not isinstance(path, str):
        return "", ""
    parts = path.split("/")
    project_id = parts[1] if len(parts) >= 2 else ""
    resource_id = parts[3] if len(parts) >= 4 else path
    return project_id, resource_id


# Full resource paths of the called topic and subscription. Each path carries its own project,
# which may differ between a subscription and its topic.
PUBSUB_TOPIC_NAME = "gcp.pubsub.topic.name"
PUBSUB_SUBSCRIPTION_NAME = "gcp.pubsub.subscription.name"

_TOPIC_PATH_RE = re.compile(r"projects/[^/]+/topics/[^/]+")
_SUBSCRIPTION_PATH_RE = re.compile(r"projects/[^/]+/subscriptions/[^/]+")


def topic_path(path: object) -> Optional[str]:
    """Return path if it is a full topic path (projects/<project>/topics/<topic>), else None."""
    if isinstance(path, str) and _TOPIC_PATH_RE.fullmatch(path):
        return path
    return None


def subscription_path(path: object) -> Optional[str]:
    """Return path if it is a full subscription path (projects/<project>/subscriptions/<name>), else None."""
    if isinstance(path, str) and _SUBSCRIPTION_PATH_RE.fullmatch(path):
        return path
    return None
