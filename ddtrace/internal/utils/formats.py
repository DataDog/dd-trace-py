import json
import logging
from typing import Any
from typing import Optional
from typing import TypeVar

# Extracted to ddtrace-internal; re-exported for this module's importers.
from _ddtrace_internal.utils.formats import asbool as asbool
from _ddtrace_internal.utils.formats import get_test_session_token as get_test_session_token
from _ddtrace_internal.utils.formats import parse_tags_str as parse_tags_str

from ddtrace.internal.constants import MAX_UINT_64BITS
from ddtrace.internal.logger import logger_name
from ddtrace.internal.native._native import flatten_key_value as flatten_key_value
from ddtrace.internal.native._native import is_sequence as is_sequence

from ..compat import ensure_text


VALUE_PLACEHOLDER = "?"
VALUE_MAX_LEN = 100
VALUE_TOO_LONG_MARK = "..."
CMD_MAX_LEN = 1000


T = TypeVar("T")


log = logging.getLogger(logger_name(__name__))


def _get_attr(o: object, attr: str, default: object) -> Any:
    # LLM SDK responses may be SDK objects or plain dicts.
    if isinstance(o, dict):
        return o.get(attr, default)
    return getattr(o, attr, default)


def safe_load_json(value: str) -> Any:
    try:
        return json.loads(value)
    except (json.JSONDecodeError, TypeError):
        return {"value": str(value)}


def deep_getattr(obj: Any, attr_string: str, default: Optional[Any] = None) -> Optional[Any]:
    """
    Returns the attribute of `obj` at the dotted path given by `attr_string`
    If no such attribute is reachable, returns `default`

    >>> deep_getattr(cass, 'cluster')
    <cassandra.cluster.Cluster object at 0xa20c350

    >>> deep_getattr(cass, 'cluster.metadata.partitioner')
    u'org.apache.cassandra.dht.Murmur3Partitioner'

    >>> deep_getattr(cass, 'i.dont.exist', default='default')
    'default'
    """
    attrs = attr_string.split(".")
    for attr in attrs:
        try:
            obj = getattr(obj, attr)
        except AttributeError:
            return default

    return obj


def stringify_cache_args(args: list[Any], value_max_len: int = VALUE_MAX_LEN, cmd_max_len: int = CMD_MAX_LEN) -> str:
    """Convert a list of arguments into a space concatenated string

    This function is useful to convert a list of cache keys
    into a resource name or tag value with a max size limit.
    """
    length = 0
    out: list[str] = []
    for arg in args:
        try:
            if isinstance(arg, (bytes, str)):
                cmd = ensure_text(arg, errors="backslashreplace")
            else:
                cmd = str(arg)

            if len(cmd) > value_max_len:
                cmd = cmd[:value_max_len] + VALUE_TOO_LONG_MARK

            if length + len(cmd) > cmd_max_len:
                prefix = cmd[: cmd_max_len - length]
                out.append("%s%s" % (prefix, VALUE_TOO_LONG_MARK))
                break

            out.append(cmd)
            length += len(cmd)
        except Exception:
            out.append(VALUE_PLACEHOLDER)
            break

    return " ".join(out)


def format_trace_id(trace_id: int) -> str:
    """Translate a trace ID to a string format supported by the backend."""
    return f"{trace_id:032x}" if trace_id > MAX_UINT_64BITS else str(trace_id)


def format_exception_type(exc_type: type) -> str:
    """Return the exception class as module.qualname, e.g. myapp.clients.UserClient.Error."""
    return f"{exc_type.__module__}.{exc_type.__qualname__}"


def _unserializable_default_repr(obj: Any) -> Any:
    try:
        # Pydantic v2
        if hasattr(obj, "model_dump") and callable(obj.model_dump):
            return obj.model_dump(mode="json")
        # Pydantic v1
        if hasattr(obj, "__fields__") and hasattr(obj, "dict") and callable(obj.dict):
            return obj.dict()
        return str(obj)
    except Exception:
        log.warning("I/O object is neither JSON serializable nor string-able. Defaulting to placeholder value instead.")
        return f"[Unserializable object: {repr(obj)}]"


# Returns None when obj can't be serialized. Typed Any because existing callers treat the result as a str.
def safe_json(obj: Any, ensure_ascii: bool = True) -> Any:
    if isinstance(obj, str):
        return obj
    try:
        # Pydantic v2
        if hasattr(obj, "model_dump") and callable(obj.model_dump):
            obj = obj.model_dump(mode="json")
        # Pydantic v1
        elif hasattr(obj, "__fields__") and hasattr(obj, "dict") and callable(obj.dict):
            obj = obj.dict()
        return json.dumps(
            obj, ensure_ascii=ensure_ascii, sort_keys=True, skipkeys=True, default=_unserializable_default_repr
        )
    except Exception:
        log.error("Failed to serialize object to JSON.", exc_info=True)
        return None
