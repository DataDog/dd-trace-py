from enum import Enum
from typing import Literal
from typing import Optional
from typing import Protocol
from typing import TypeVar
from typing import Union

from ddtrace._trace.processor import TraceProcessor
from ddtrace.constants import SPAN_KIND
from ddtrace.internal.settings.peer_service import PeerServiceConfig


class _Unset(Enum):
    VALUE = 0


_UNSET: Literal[_Unset.VALUE] = _Unset.VALUE


class _PeerServiceSpan(Protocol):
    def get_tag(self, key: str) -> Optional[str]: ...

    def _set_attribute(self, key: str, value: str) -> None: ...


_SpanT = TypeVar("_SpanT", bound=_PeerServiceSpan)


class PeerServiceProcessor(TraceProcessor):
    def __init__(self, peer_service_config: PeerServiceConfig) -> None:
        self._config = peer_service_config
        self._set_defaults_enabled = self._config.set_defaults_enabled
        self._mapping = self._config.peer_service_mapping

    def process_trace(self, trace: list[_SpanT]) -> Optional[list[_SpanT]]:
        if not trace:
            return None

        tag_name = self._config.tag_name
        if not self._set_defaults_enabled:
            for span in trace:
                tag = span.get_tag(tag_name)
                if tag:
                    self._update_peer_service_tags(span, tag)
        else:
            enabled_kinds = self._config.enabled_span_kinds
            for span in trace:
                tag = span.get_tag(tag_name)
                if tag or span.get_tag(SPAN_KIND) in enabled_kinds:
                    self._update_peer_service_tags(span, tag)

        return trace

    def _update_peer_service_tags(
        self, span: _PeerServiceSpan, tag: Union[Optional[str], Literal[_Unset.VALUE]] = _UNSET
    ) -> None:
        cfg = self._config
        tag_name = cfg.tag_name
        if tag is _UNSET:
            tag = span.get_tag(tag_name)

        if tag:  # If the tag already exists, assume it is user generated
            span._set_attribute(cfg.source_tag_name, tag_name)
        else:
            for data_source in cfg.prioritized_data_sources:
                tag = span.get_tag(data_source)
                if tag:
                    span._set_attribute(tag_name, tag)
                    span._set_attribute(cfg.source_tag_name, data_source)
                    break

        if tag is not None and tag in self._mapping:
            span._set_attribute(cfg.remap_tag_name, tag)
            span._set_attribute(tag_name, self._mapping[tag])
