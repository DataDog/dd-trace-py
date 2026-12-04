from typing import TYPE_CHECKING  # noqa:F401
from typing import Any  # noqa:F401
from typing import Optional  # noqa:F401
from typing import Protocol  # noqa:F401
from typing import Union  # noqa:F401
from typing import cast  # noqa:F401

from ddtrace.internal import _service_state
from ddtrace.internal.constants import _SERVICE_SOURCE
from ddtrace.internal.settings._config import config


if TYPE_CHECKING:  # pragma: no cover
    from ddtrace.internal.settings.integration import IntegrationConfig  # noqa:F401


class _ServiceOverride(Protocol):
    service: Optional[str]


class _SpanLike(Protocol):
    service: Optional[str]

    def set_tag(self, key: str, value: Any) -> None: ...


def int_service(
    pin: Optional[_ServiceOverride], int_config: "IntegrationConfig", default: Optional[str] = None
) -> Optional[str]:
    """Returns the service name for an integration which is internal
    to the application. Internal meaning that the work belongs to the
    user's application. Eg. Web framework, sqlalchemy, web servers.

    For internal integrations we prioritize overrides, then global defaults and
    lastly the default provided by the integration.
    """
    # Explicit service overrides take precedence over integration configuration.
    if pin is not None and pin.service:
        return pin.service

    # Config is next since it is also configured via code
    # Note that both service and service_name are used by
    # integrations.
    if "service" in int_config and int_config.service is not None:
        return cast(str, int_config.service)
    if "service_name" in int_config and int_config.service_name is not None:
        return cast(str, int_config.service_name)

    global_service = int_config.global_config._get_service()
    # We check if global_service != _inferred_base_service since global service (config.service)
    # defaults to _inferred_base_service when no DD_SERVICE is set. In this case, we want to not
    # use the inferred base service value, and instead use the integration default service. If we
    # didn't do this, we would have a massive breaking change from adding inferred_base_service.
    # A user-provided service (e.g. DD_SERVICE) must still win when it happens to equal the
    # inferred base service, matching Config._get_service().
    if global_service and (
        int_config.global_config._is_user_provided_service
        or global_service != int_config.global_config._inferred_base_service
    ):
        return cast(str, global_service)

    if "_default_service" in int_config and int_config._default_service is not None:
        return cast(str, int_config._default_service)

    if default is None and global_service:
        return cast(str, global_service)

    return default


def ext_service(
    pin: Optional[_ServiceOverride], int_config: "IntegrationConfig", default: Optional[str] = None
) -> Optional[str]:
    """Returns the service name for an integration which is external
    to the application. External meaning that the integration generates
    spans wrapping code that is outside the scope of the user's application. Eg. A database, RPC, cache, etc.
    """
    if pin is not None and pin.service:
        return pin.service

    service = int_config.get("service")
    if service is not None:
        return cast(str, service)
    service_name = int_config.get("service_name")
    if service_name is not None:
        return cast(str, service_name)

    default_service = int_config.get("_default_service")
    if default_service is not None:
        return cast(str, default_service)

    # A default is required since it's an external service.
    return default


def set_service_and_source(
    span: _SpanLike,
    service: str,
    int_config: Union["IntegrationConfig", "dict[str, Any]"],
    default_service_key: str = "_default_service",
) -> None:
    service_source = ""
    service_mapping = config.service_mapping
    mapped_service = service_mapping.get(service, service) if service_mapping else service
    if service != mapped_service:
        service_source = "opt.service_mapping"
        service = mapped_service
    elif int_config.get("split_by_domain", False):
        service_source = "opt.split_by_domain"
    # NB "not service" here makes svc_src make sense in cases of service inheritance
    elif not service or service == int_config.get(default_service_key):
        integration_name: Optional[str] = getattr(int_config, "integration_name", None)
        if integration_name is not None:
            service_source = integration_name
        elif isinstance(int_config, dict):
            service_source = int_config.get("integration_name", "")
    elif _service_state.is_user_provided_service():
        service_source = "m"
    if service_source:
        span.set_tag(_SERVICE_SOURCE, service_source)
    if service and span.service != service:
        span.service = service
