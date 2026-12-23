from __future__ import annotations

import re
from typing import Any
from typing import Optional

from kombu.transport import get_transport_cls

from ddtrace.contrib.internal.celery.utils import is_app_patched
from ddtrace.internal import core
from ddtrace.internal import datastreams as _datastreams
from ddtrace.internal.datastreams.processor import PROPAGATION_KEY_BASE_64
from ddtrace.internal.datastreams.processor import DsmPathwayCodec
from ddtrace.internal.datastreams.utils import PRODUCE_CHECKPOINT_KEY
from ddtrace.internal.datastreams.utils import _calculate_byte_size


_BROKER_TYPES = {
    "amqp": "rabbitmq",
    "amqps": "rabbitmq",
    "pyamqp": "rabbitmq",
    "librabbitmq": "rabbitmq",
    "redis": "redis",
    "rediss": "redis",
    "sentinel": "redis",
}
_DELAYED_DELIVERY_PREFIX = re.compile(r"^(?:[01]\.){28}")


def _broker_type(app: Any, side_url_setting: str) -> Optional[str]:
    conf = app.conf
    url = getattr(conf, side_url_setting, None) or conf.broker_url
    if isinstance(url, (list, tuple)):
        url = url[0] if url else None
    url_text = str(url).split(";", 1)[0] if url else ""
    transport = _transport_name(_transport(conf.get("broker_transport"), url_text))
    if not isinstance(transport, str):
        return None
    return _BROKER_TYPES.get(transport.lower())


def _transport_name(transport: Any) -> Any:
    if isinstance(transport, str) and ("." in transport or ":" in transport):
        try:
            transport = get_transport_cls(transport)
        except (AttributeError, ImportError, KeyError, ValueError):
            return None
    if isinstance(transport, type):
        return getattr(transport, "driver_type", None)
    return transport


def _transport(configured: Any, url_text: str) -> Any:
    if "://" not in url_text:
        return configured or "amqp"
    scheme = url_text.split("://", 1)[0]
    if "+" in scheme:
        return scheme.split("+", 1)[0]
    return configured or scheme


def _edge_tags(direction: str, exchange: Optional[str], routing_key: Optional[str], broker_type: str) -> list[str]:
    if routing_key:
        if broker_type == "rabbitmq":
            routing_key = _DELAYED_DELIVERY_PREFIX.sub("", routing_key, count=1)
        return [f"direction:{direction}", f"topic:{routing_key}", f"type:{broker_type}"]
    tags = [f"direction:{direction}"]
    if exchange:
        tags.append(f"exchange:{exchange}")
    tags.append(f"type:{broker_type}")
    return tags


def _exchange_name(exchange: Any) -> Optional[str]:
    name = getattr(exchange, "name", exchange)
    return name if isinstance(name, str) else None


def _routing_key(value: Any) -> Optional[str]:
    return value if isinstance(value, str) and value else None


def _arguments_size(args: Any, kwargs: Any) -> int:
    size = _calculate_byte_size(kwargs)
    if isinstance(args, (list, tuple)):
        size += sum(_calculate_byte_size(arg) for arg in args)
    return size


def _body_size(body: Any) -> int:
    if isinstance(body, tuple) and len(body) >= 2:
        return _arguments_size(body[0], body[1])
    if isinstance(body, dict):
        return _arguments_size(body.get("args"), body.get("kwargs"))
    return _calculate_byte_size(body)


def dsm_celery_task_publish(app: Any, signal_kwargs: dict[str, Any], span: Optional[Any]) -> None:
    resolve_app = getattr(app, "_get_current_object", None)
    if resolve_app is not None:
        app = resolve_app()
    if not is_app_patched(app):
        return
    headers = signal_kwargs.get("headers")
    if not isinstance(headers, dict):
        return
    exchange = _exchange_name(signal_kwargs.get("exchange"))
    broker_type = _broker_type(app, "broker_write_url")
    if broker_type is None:
        return
    p = _datastreams.data_streams_processor()
    if p is None:
        return

    tags = _edge_tags("out", exchange, _routing_key(signal_kwargs.get("routing_key")), broker_type)
    payload_size = _body_size(signal_kwargs.get("body"))
    ctx = p.set_checkpoint(tags, payload_size=payload_size, span=span)
    DsmPathwayCodec.encode(ctx, headers)
    core.set_item(PRODUCE_CHECKPOINT_KEY, (headers.get(PROPAGATION_KEY_BASE_64), ctx.hash))


def dsm_celery_task_prerun(task: Any, span: Optional[Any]) -> None:
    request = task.request
    if getattr(request, "is_eager", False):
        return
    delivery_info = getattr(request, "delivery_info", None) or {}
    exchange = _exchange_name(delivery_info.get("exchange"))
    broker_type = _broker_type(task.app, "broker_read_url")
    if broker_type is None:
        return
    p = _datastreams.data_streams_processor()
    if p is None:
        return

    carrier = vars(request)
    message_headers = carrier.get("headers")
    if not isinstance(message_headers, dict):
        message_headers = {}
    tags = _edge_tags("in", exchange, _routing_key(delivery_info.get("routing_key")), broker_type)
    carrier = {**message_headers, **carrier}
    payload_size = _arguments_size(carrier.get("args"), carrier.get("kwargs"))
    if PROPAGATION_KEY_BASE_64 in carrier:
        payload_size += _calculate_byte_size({PROPAGATION_KEY_BASE_64: carrier[PROPAGATION_KEY_BASE_64]})
    ctx = DsmPathwayCodec.decode(carrier, p)
    ctx.set_checkpoint(tags, payload_size=payload_size, span=span)


core.on("celery.task.publish.pre", dsm_celery_task_publish)
core.on("celery.task.prerun", dsm_celery_task_prerun)
