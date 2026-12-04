"""Extracted from dd-trace-py (``ddtrace/internal/utils/formats.py`` at
DataDog/dd-trace-py@3577325a9c6d7a1def9f8f949a8a062e8fdfc46b).
"""

import json
import logging
from typing import Any
from typing import Optional
from typing import TypeVar
from typing import Union

from _ddtrace_internal.constants import MAX_UINT_64BITS
from _ddtrace_internal.logger import logger_name
from _ddtrace_internal.settings import env
from _ddtrace_native._native import flatten_key_value as flatten_key_value
from _ddtrace_native._native import is_sequence as is_sequence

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


def asbool(value: Union[str, bool, None]) -> bool:
    """Convert the given String to a boolean object.

    Accepted values are `True` and `1`.
    """
    if value is None:
        return False

    if isinstance(value, bool):
        return value

    return value.lower() in ("true", "1")


def parse_tags_str(tags_str: Optional[str], sep: Optional[str] = None) -> dict[str, str]:
    """
    Parses a string containing key-value pairs and returns a dictionary.
    Key-value pairs are delimited by ':', and pairs are separated by whitespace, comma, OR BOTH.

    This implementation aligns with the way tags are parsed by the Agent and other Datadog SDKs

    :param tags_str: A string of the above form to parse tags from.
    :param sep: An explicit pair separator to use instead of auto-detecting one. Callers whose
        values may themselves contain whitespace (and no comma) should pass "," here to avoid an
        incorrect whitespace-based split.
    :return: A dict containing the tags that were parsed.
    """
    res: dict[str, str] = {}
    if not tags_str:
        return res
    # falling back to comma as separator
    sep = sep if sep is not None else ("," if "," in tags_str else " ")

    for tag in tags_str.split(sep):
        tag = tag.strip()
        if not tag:
            # skip empty tags
            continue
        elif ":" in tag:
            # if tag contains a colon, split on the first colon
            key, val = tag.split(":", 1)
        else:
            # if tag does not contain a colon, use the whole string as the key
            key, val = tag, ""
        key, val = key.strip(), val.strip()
        if key:
            # only add the tag if the key is not empty
            res[key] = val
    return res


def get_test_session_token() -> Optional[str]:
    """Resolve the dd-apm-test-agent session token from the environment.

    Reads the token from the canonical ``_DD_TRACE_WRITER_ADDITIONAL_HEADERS`` env var
    (the ``X-Datadog-Test-Session-Token`` header that the trace writer, Remote Config
    client, and telemetry worker all forward via ``Endpoint.test_token``); returns
    ``None`` when unset. Extracted here so callers share one parse, and so Remote Config
    and telemetry can resolve the token without importing the trace writer module (which
    drags in ``settings.asm`` — an unnecessary coupling on their runtime paths).
    """
    additional_headers = env.get("_DD_TRACE_WRITER_ADDITIONAL_HEADERS")
    if not additional_headers:
        return None
    return parse_tags_str(additional_headers).get("X-Datadog-Test-Session-Token")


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
