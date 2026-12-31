"""
Some utils used by the dogtrace kombu integration
"""

from typing import Any
from typing import cast

from ddtrace.ext import kombu as kombux
from ddtrace.ext import net


PUBLISH_BODY_IDX = 0
PUBLISH_ROUTING_KEY = 6
PUBLISH_EXCHANGE_IDX = 9

HEADER_POS = 4


def extract_conn_tags(connection: Any) -> dict[str, Any]:
    """Transform kombu conn info into dogtrace metas"""
    try:
        host = connection.hostname
        # _set_attribute preserves value types; normalize the port to keep it a metric.
        port_value: Any = connection.port
        try:
            port_value = int(port_value)
        except (TypeError, ValueError):
            pass
        return {
            net.TARGET_HOST: host,
            net.TARGET_PORT: port_value,
            kombux.VHOST: connection.virtual_host,
        }
    except AttributeError:
        # Unlikely that we don't have .hostname, .port or .virtual_host but let's not die over it
        return {}


def get_exchange_from_args(args: tuple[Any, ...]) -> str:
    """Extract the exchange

    The publish method extracts the name and hands that off to _publish (what we patch)
    """

    return cast(str, args[PUBLISH_EXCHANGE_IDX])


def get_routing_key_from_args(args: tuple[Any, ...]) -> str:
    """Extract the routing key"""

    name = cast(str, args[PUBLISH_ROUTING_KEY])
    return name


def get_body_length_from_args(args: tuple[Any, ...]) -> int:
    """Extract the length of the body"""

    length = len(args[PUBLISH_BODY_IDX])
    return length
