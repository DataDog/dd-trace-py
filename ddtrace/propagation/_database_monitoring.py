from __future__ import annotations

from functools import lru_cache
import re
from typing import TYPE_CHECKING
from typing import Literal
from typing import Optional
from typing import Union

import ddtrace
from ddtrace import config as dd_config
from ddtrace.contrib._events.dbapi import DatabaseQueryPrepareEvent
from ddtrace.internal import core
from ddtrace.internal import process_tags
from ddtrace.internal.constants import PROPAGATED_HASH
from ddtrace.internal.logger import get_logger
from ddtrace.internal.settings.peer_service import _ps_config
from ddtrace.internal.span_bus import find_span_on_context
from ddtrace.vendor.sqlcommenter import _generate_comment_from_metadata
from ddtrace.vendor.sqlcommenter import generate_sql_comment as _generate_sql_comment
from ddtrace.vendor.sqlcommenter import url_quote as _url_quote

from ..internal import compat
from ..internal.settings._database_monitoring import dbm_config
from ..internal.utils import get_argument_value
from ..internal.utils import set_argument_value


if TYPE_CHECKING:
    from ddtrace.trace import Span


DBM_PARENT_SERVICE_NAME_KEY: Literal["ddps"] = "ddps"
DBM_DATABASE_SERVICE_NAME_KEY: Literal["dddbs"] = "dddbs"
DBM_PEER_HOSTNAME_KEY: Literal["ddh"] = "ddh"
DBM_PEER_DB_NAME_KEY: Literal["dddb"] = "dddb"
DBM_PEER_SERVICE_KEY: Literal["ddprs"] = "ddprs"
DBM_ENVIRONMENT_KEY: Literal["dde"] = "dde"
DBM_VERSION_KEY: Literal["ddpv"] = "ddpv"
DBM_SERVICE_HASH: Literal["ddsh"] = "ddsh"
DBM_TRACE_PARENT_KEY: Literal["traceparent"] = "traceparent"
DBM_TRACE_INJECTED_TAG: Literal["_dd.dbm_trace_injected"] = "_dd.dbm_trace_injected"
DBM_PROPAGATION_MODE_DYNAMIC_SERVICE: Literal["dynamic_service"] = "dynamic_service"
_DBM_INJECTION_MODES = ("full", "service", DBM_PROPAGATION_MODE_DYNAMIC_SERVICE)
_UNSAFE_TRACEPARENT_SEARCH = re.compile(r"[^0-9a-fA-F-]").search

log = get_logger(__name__)


@lru_cache(maxsize=64)
def _build_static_dbm_metadata(
    dddb: Optional[str],
    dddbs: Optional[str],
    dde: Optional[str],
    ddh: Optional[str],
    ddprs: Optional[str],
    ddps: Optional[str],
    ddpv: Optional[str],
    ddsh: Optional[str],
) -> tuple[str, str, str, str]:
    """Build and cache formatted DBM comment strings for static metadata keys.

    Keys are emitted in sorted order (dddb < dddbs < dde < ddh < ddprs < ddps < ddpv < ddsh),
    all of which sort before traceparent. Returns (metadata_comment, metadata_full_prefix,
    sql_comment, sql_full_prefix).
    """
    parts: list[str] = []
    if dddb is not None:
        parts.append(f"{DBM_PEER_DB_NAME_KEY}={_url_quote(dddb)!r}")
    if dddbs is not None:
        parts.append(f"{DBM_DATABASE_SERVICE_NAME_KEY}={_url_quote(dddbs)!r}")
    if dde is not None:
        parts.append(f"{DBM_ENVIRONMENT_KEY}={_url_quote(dde)!r}")
    if ddh is not None:
        parts.append(f"{DBM_PEER_HOSTNAME_KEY}={_url_quote(ddh)!r}")
    if ddprs is not None:
        parts.append(f"{DBM_PEER_SERVICE_KEY}={_url_quote(ddprs)!r}")
    if ddps is not None:
        parts.append(f"{DBM_PARENT_SERVICE_NAME_KEY}={_url_quote(ddps)!r}")
    if ddpv is not None:
        parts.append(f"{DBM_VERSION_KEY}={_url_quote(ddpv)!r}")
    if ddsh is not None:
        parts.append(f"{DBM_SERVICE_HASH}={_url_quote(ddsh)!r}")
    if not parts:
        return "", f"{DBM_TRACE_PARENT_KEY}=", "", f"/*{DBM_TRACE_PARENT_KEY}="
    metadata = ",".join(parts)
    return (
        metadata.strip() + " ",
        f"{metadata},{DBM_TRACE_PARENT_KEY}=",
        f"/*{metadata}*/ ",
        f"/*{metadata},{DBM_TRACE_PARENT_KEY}=",
    )


def _should_inject_sql_basehash() -> bool:
    mode = dbm_config.propagation_mode
    return mode == DBM_PROPAGATION_MODE_DYNAMIC_SERVICE or (mode == "service" and dbm_config.inject_sql_basehash)


def default_sql_injector(dbm_comment: str, sql_statement: Union[str, bytes]) -> Union[str, bytes]:
    try:
        if isinstance(sql_statement, bytes):
            return dbm_comment.encode("utf-8", errors="strict") + sql_statement
        return dbm_comment + sql_statement
    except (TypeError, ValueError):
        log.warning(
            "Linking Database Monitoring profiles to spans is not supported for the following query type: %s. "
            "To disable this feature please set the following environment variable: "
            "DD_DBM_PROPAGATION_MODE=disabled",
            type(sql_statement),
        )
    return sql_statement


class _DBM_Propagator:
    def __init__(
        self,
        sql_pos,
        sql_kw,
        comment_injector=default_sql_injector,
        comment_generator=_generate_sql_comment,
        peer_hostname_tag="out.host",
        peer_db_name_tag="db.name",
        peer_service_tag="peer.service",
    ):
        self.sql_pos = sql_pos
        self.sql_kw = sql_kw
        self.comment_injector = comment_injector
        self.comment_generator = comment_generator
        self.peer_hostname_tag = peer_hostname_tag
        self.peer_db_name_tag = peer_db_name_tag
        self.peer_service_tag = peer_service_tag

    def inject(self, dbspan, args, kwargs):
        # run sampling before injection to propagate correct sampling priority
        if dbspan.context.sampling_priority is None:
            ddtrace.tracer.sample(dbspan._local_root)

        dbm_comment = self._get_dbm_comment(dbspan)
        if dbm_comment is None:
            # injection_mode is disabled
            return args, kwargs

        # the base hash is injected in the comment and on the span tags for correlation purpose
        if _should_inject_sql_basehash() and (base_hash := process_tags.base_hash):
            dbspan._set_attribute(PROPAGATED_HASH, str(base_hash))

        original_sql_statement = get_argument_value(args, kwargs, self.sql_pos, self.sql_kw)
        # add dbm comment to original_sql_statement
        sql_with_dbm_tags = self.comment_injector(dbm_comment, original_sql_statement)
        # replace the original query or procedure with sql_with_dbm_tags
        args, kwargs = set_argument_value(args, kwargs, self.sql_pos, self.sql_kw, sql_with_dbm_tags)
        return args, kwargs

    def _get_dbm_comment(self, db_span: Span) -> Optional[str]:
        """Generate DBM trace injection comment and updates span tags
        This method will set the ``_dd.dbm_trace_injected: "true"`` tag
        on ``db_span`` if the configured injection mode is ``"full"``.
        """
        propagation_mode = dbm_config.propagation_mode
        if propagation_mode == "disabled":
            return None

        # set the following tags if DBM injection mode is full, service, or dynamic_service
        # DEV: This runs on every DB span, so use the cached module-level singleton, which resolves
        # the config once and caches it. A fresh PeerServiceConfig() has _set_defaults_enabled=None
        # and re-reads the config via get_config() on every span; get_config() reports configuration
        # telemetry on each read, so per-span instances leak telemetry config entries unboundedly
        # on high-query services (issue #18800). Keep this on the shared singleton.
        peer_db_name = db_span.get_tag(self.peer_db_name_tag)
        service_name_key = db_span.service
        if _ps_config.set_defaults_enabled:
            db_name = peer_db_name if self.peer_db_name_tag == "db.name" else db_span.get_tag("db.name")
            if db_name:
                service_name_key = db_name if isinstance(db_name, str) else compat.ensure_text(db_name)

        peer_hostname = db_span.get_tag(self.peer_hostname_tag)
        peer_service = db_span.get_tag(self.peer_service_tag)

        is_full = propagation_mode == "full"
        traceparent = None
        if is_full:
            db_span._set_attribute(DBM_TRACE_INJECTED_TAG, "true")
            traceparent = db_span.context._traceparent

        base_hash_str = (
            str(base_hash)
            if (
                (
                    propagation_mode == DBM_PROPAGATION_MODE_DYNAMIC_SERVICE
                    or (propagation_mode == "service" and dbm_config.inject_sql_basehash)
                )
                and (base_hash := process_tags.base_hash)
            )
            else None
        )

        comment_generator = self.comment_generator
        if comment_generator is _generate_sql_comment or comment_generator is _generate_comment_from_metadata:
            metadata_comment, metadata_full_prefix, sql_comment, sql_full_prefix = _build_static_dbm_metadata(
                peer_db_name or None,
                service_name_key,
                dd_config.env,
                peer_hostname or None,
                peer_service or None,
                dd_config.service,
                dd_config.version,
                base_hash_str,
            )
            if comment_generator is _generate_sql_comment:
                if not is_full or traceparent is None:
                    return sql_comment
                if isinstance(traceparent, str) and _UNSAFE_TRACEPARENT_SEARCH(traceparent) is None:
                    return f"{sql_full_prefix}'{traceparent}'*/ "
                return f"{sql_full_prefix}{_url_quote(traceparent)!r}*/ "
            if not is_full or traceparent is None:
                return metadata_comment
            if isinstance(traceparent, str) and _UNSAFE_TRACEPARENT_SEARCH(traceparent) is None:
                return f"{metadata_full_prefix}'{traceparent}' "
            return f"{metadata_full_prefix}{_url_quote(traceparent)!r}".strip() + " "

        dbm_tags = {
            DBM_PARENT_SERVICE_NAME_KEY: dd_config.service,
            DBM_ENVIRONMENT_KEY: dd_config.env,
            DBM_VERSION_KEY: dd_config.version,
            DBM_DATABASE_SERVICE_NAME_KEY: service_name_key,
        }

        if peer_db_name:
            dbm_tags[DBM_PEER_DB_NAME_KEY] = peer_db_name

        if peer_hostname:
            dbm_tags[DBM_PEER_HOSTNAME_KEY] = peer_hostname

        if peer_service:
            dbm_tags[DBM_PEER_SERVICE_KEY] = peer_service

        if is_full:
            dbm_tags[DBM_TRACE_PARENT_KEY] = traceparent

        if base_hash_str is not None:
            dbm_tags[DBM_SERVICE_HASH] = base_hash_str

        comment = comment_generator(**dbm_tags)
        if comment:
            # replace leading whitespace with trailing whitespace
            return comment.strip() + " "
        return ""


def handle_dbm_injection(int_config, span, args, kwargs):
    dbm_propagator = getattr(int_config, "_dbm_propagator", None)
    if dbm_propagator:
        args, kwargs = dbm_propagator.inject(span, args, kwargs)

    return span, args, kwargs


def handle_query_prepare_event(event: DatabaseQueryPrepareEvent) -> None:
    if not event.supports_query_rewriting:
        return
    span = find_span_on_context(event.context)
    if span is None:
        return
    _, args, kwargs = handle_dbm_injection(event.context.event.integration_config, span, event.args, event.kwargs)
    event.args, event.kwargs = args, kwargs


def listen():
    if dbm_config.propagation_mode in _DBM_INJECTION_MODES:
        core.on(DatabaseQueryPrepareEvent.event_name, handle_query_prepare_event)
        core.on("pymongo.execute", handle_dbm_injection, "result")


def unlisten():
    core.reset_listeners(DatabaseQueryPrepareEvent.event_name, handle_query_prepare_event)
    core.reset_listeners("pymongo.execute", handle_dbm_injection)


listen()
