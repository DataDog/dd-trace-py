from __future__ import annotations

from contextvars import ContextVar
from typing import Any
from typing import Optional
import weakref

from kombu.transport import get_transport_cls

from ddtrace.internal import core
from ddtrace.internal import datastreams as _datastreams
from ddtrace.internal import forksafe
from ddtrace.internal.datastreams.kombu import register_celery_state
from ddtrace.internal.datastreams.processor import DsmPathwayCodec
from ddtrace.internal.datastreams.utils import _calculate_byte_size


_patched_apps: weakref.WeakSet[Any] = weakref.WeakSet()
_patched_apps_lock = forksafe.Lock()
_MAX_IN_FLIGHT_PUBLISHES = 16
_in_flight_publishes: ContextVar[tuple[tuple[dict[str, Any], int], ...]] = ContextVar(
    "dsm_celery_in_flight_publishes", default=()
)

_BROKER_TYPES = {
    "amqp": "rabbitmq",
    "amqps": "rabbitmq",
    "pyamqp": "rabbitmq",
    "librabbitmq": "rabbitmq",
    "redis": "redis",
    "rediss": "redis",
    "sentinel": "redis",
}


def _broker_type(app: Any, side_url_setting: str) -> Optional[str]:
    conf = app.conf
    url = getattr(conf, side_url_setting, None) or conf.broker_url
    if isinstance(url, (list, tuple)):
        url = url[0] if url else None
    url_text = str(url) if url else ""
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


def _is_patched(app: Any) -> bool:
    return bool(getattr(app, "__datadog_patch", False)) or any(
        base.__dict__.get("__datadog_patch", False) for base in type(app).__mro__
    )


def _remember_app(app: Any) -> None:
    if app in _patched_apps:
        return
    with _patched_apps_lock:
        _patched_apps.add(app)


def instrumented() -> bool:
    with _patched_apps_lock:
        apps = list(_patched_apps)
    return any(_is_patched(app) for app in apps)


def checkpointed_publish_hash(headers: Any) -> Optional[int]:
    for published_headers, pathway_hash in reversed(_in_flight_publishes.get()):
        if published_headers is headers:
            return pathway_hash
    return None


def dsm_celery_task_published(signal_kwargs: dict[str, Any]) -> None:
    headers = signal_kwargs.get("headers")
    in_flight = _in_flight_publishes.get()
    for index in range(len(in_flight) - 1, -1, -1):
        if in_flight[index][0] is headers:
            _in_flight_publishes.set(in_flight[:index] + in_flight[index + 1 :])
            return


def dsm_celery_app_patched(app: Any) -> None:
    _remember_app(app)


def dsm_celery_task_publish(app: Any, signal_kwargs: dict[str, Any], span: Optional[Any]) -> None:
    resolve_app = getattr(app, "_get_current_object", None)
    if resolve_app is not None:
        app = resolve_app()
    if not _is_patched(app):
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
    _remember_app(app)

    tags = _edge_tags("out", exchange, _routing_key(signal_kwargs.get("routing_key")), broker_type)
    payload_size = _body_size(signal_kwargs.get("body")) + _calculate_byte_size(headers)
    ctx = p.set_checkpoint(tags, payload_size=payload_size, span=span)
    DsmPathwayCodec.encode(ctx, headers)
    _in_flight_publishes.set((_in_flight_publishes.get() + ((headers, ctx.hash),))[-_MAX_IN_FLIGHT_PUBLISHES:])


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
    _remember_app(task.app)

    carrier = vars(request)
    message_headers = carrier.get("headers")
    if not isinstance(message_headers, dict):
        message_headers = {}
    tags = _edge_tags("in", exchange, _routing_key(delivery_info.get("routing_key")), broker_type)
    payload_size = _calculate_byte_size(message_headers) + _arguments_size(carrier.get("args"), carrier.get("kwargs"))
    ctx = DsmPathwayCodec.decode({**message_headers, **carrier}, p)
    ctx.set_checkpoint(tags, payload_size=payload_size, span=span)


register_celery_state(instrumented, checkpointed_publish_hash)
core.on("celery.app.patched", dsm_celery_app_patched)
core.on("celery.task.publish.pre", dsm_celery_task_publish)
core.on("celery.task.publish.post", dsm_celery_task_published)
core.on("celery.task.prerun", dsm_celery_task_prerun)
