import logging

import pytest

from ddtrace.internal.settings import _database_monitoring
from ddtrace.propagation._database_monitoring import default_sql_injector
from tests.utils import override_env


def test_propagation_mode_configuration():
    # Ensure Database Monitoring support is disabled by default
    # TODO: Enable DBM support by default
    assert _database_monitoring.dbm_config.propagation_mode == "disabled"

    # Ensure service is a valid injection mode
    with override_env(dict(DD_DBM_PROPAGATION_MODE="service")):
        config = _database_monitoring.DatabaseMonitoringConfig()
        assert config.propagation_mode == "service"

    # Ensure full is a valid injection mode
    with override_env(dict(DD_DBM_PROPAGATION_MODE="full")):
        config = _database_monitoring.DatabaseMonitoringConfig()
        assert config.propagation_mode == "full"

    # Ensure dynamic_service is a valid injection mode
    with override_env(dict(DD_DBM_PROPAGATION_MODE="dynamic_service")):
        config = _database_monitoring.DatabaseMonitoringConfig()
        assert config.propagation_mode == "dynamic_service"

    # Ensure an invalid injection mode raises a ValueError
    with override_env(dict(DD_DBM_PROPAGATION_MODE="notaninjectionmode")):
        with pytest.raises(ValueError) as excinfo:
            _database_monitoring.DatabaseMonitoringConfig()
    assert (
        excinfo.value.args[0] == "Invalid value for environment variable DD_DBM_PROPAGATION_MODE: "
        "value must be one of ['disabled', 'dynamic_service', 'full', 'service']"
    )


@pytest.mark.subprocess(env=dict(DD_DBM_PROPAGATION_MODE="disabled"))
def test_get_dbm_comment_disabled_mode():
    from ddtrace.propagation import _database_monitoring
    from ddtrace.trace import tracer

    with tracer.trace("dbspan", service="orders-db") as dbspan:
        # when dbm propagation mode is disabled sqlcomments should NOT be generated
        dbm_popagator = _database_monitoring._DBM_Propagator(0, "query")
        sqlcomment = dbm_popagator._get_dbm_comment(dbspan)
        assert sqlcomment is None

        # when dbm propagation mode is disabled dbm_popagator.inject should NOT add dbm tags to args/kwargs
        args, kwargs = ("SELECT * from table;",), {}
        new_args, new_kwargs = dbm_popagator.inject(dbspan, args, kwargs)
        assert new_kwargs == kwargs
        assert new_args == args

        # when dbm propagation is disabled dbm tags should not be set
        assert dbspan.get_tag(_database_monitoring.DBM_TRACE_INJECTED_TAG) is None


@pytest.mark.subprocess(
    env=dict(
        DD_DBM_PROPAGATION_MODE="service",
        DD_SERVICE="orders-app",
        DD_ENV="staging",
        DD_VERSION="v7343437-d7ac743",
    )
)
def test_dbm_propagation_service_mode():
    from ddtrace.propagation import _database_monitoring
    from ddtrace.trace import tracer

    with tracer.trace("dbspan", service="orders-db") as dbspan:
        # when dbm propagation is service mode sql comments should be generated with dbm tags
        dbm_popagator = _database_monitoring._DBM_Propagator(0, "query")
        sqlcomment = dbm_popagator._get_dbm_comment(dbspan)
        assert sqlcomment == "/*dddbs='orders-db',dde='staging',ddps='orders-app',ddpv='v7343437-d7ac743'*/ "

        # when dbm propagation mode is service dbm_popagator.inject SHOULD add dbm tags to args/kwargs
        args, kwargs = ("SELECT * from table;",), {}
        new_args, new_kwargs = dbm_popagator.inject(dbspan, args, kwargs.copy())
        assert new_kwargs == {}
        assert new_args == (sqlcomment + args[0],)

        # ensure that dbm tag is not set (only required in full mode)
        assert dbspan.get_tag(_database_monitoring.DBM_TRACE_INJECTED_TAG) is None


@pytest.mark.subprocess(
    env=dict(
        DD_DBM_PROPAGATION_MODE="full",
        DD_SERVICE="orders-app",
        DD_ENV="staging",
        DD_VERSION="v7343437-d7ac743",
    )
)
def test_dbm_propagation_full_mode():
    from ddtrace.propagation import _database_monitoring
    from ddtrace.trace import tracer

    with tracer.trace("dbspan", service="orders-db") as dbspan:
        # since inject() below will call the sampler we just call the sampler here
        # so sampling priority will align in the traceparent
        tracer.sample(dbspan._local_root)

        # when dbm propagation mode is full sql comments should be generated with dbm tags and traceparent keys
        dbm_popagator = _database_monitoring._DBM_Propagator(0, "procedure")
        sqlcomment = dbm_popagator._get_dbm_comment(dbspan)
        # assert tags sqlcomment contains the correct value
        assert (
            sqlcomment
            == "/*dddbs='orders-db',dde='staging',ddps='orders-app',ddpv='v7343437-d7ac743',traceparent='%s'*/ "
            % (dbspan.context._traceparent,)
        )

        # when dbm propagation mode is full dbm_popagator.inject SHOULD add dbm tags and traceparent to args/kwargs
        args, kwargs = tuple(), {"procedure": "SELECT * from table;"}
        new_args, new_kwargs = dbm_popagator.inject(dbspan, args, kwargs.copy())
        # assert that keyword was updated
        assert new_kwargs == {"procedure": sqlcomment + kwargs["procedure"]}
        # assert that args remain unchanged
        assert new_args == args

        # ensure that dbm tag is set (required for full mode)
        assert dbspan.get_tag(_database_monitoring.DBM_TRACE_INJECTED_TAG) == "true"


@pytest.mark.subprocess(
    env=dict(
        DD_DBM_PROPAGATION_MODE="full",
        DD_SERVICE="orders-app",
        DD_ENV="staging",
        DD_VERSION="v7343437-d7ac743",
    )
)
def test_dbm_full_mode_child_of_remote_context_carries_remote_trace_id():
    # A local db span started under a remote (distributed) 128-bit context must carry the
    # remote trace id in its full-mode DBM traceparent. The child span's context is a lazy
    # copy of the remote parent-context that shares _meta (which holds the extracted W3C
    # traceparent) by reference, so the remote 128-bit trace id is preserved even though the
    # child's own context is local (not remote).
    from ddtrace.internal.constants import W3C_TRACEPARENT_KEY
    from ddtrace.propagation import _database_monitoring
    from ddtrace.propagation.http import HTTPPropagator
    from ddtrace.trace import tracer

    remote_trace_id_hex = "deadbeefdeadbeef1234567890abcdef"  # 128-bit remote trace id
    remote_ctx = HTTPPropagator.extract(
        {
            "traceparent": "00-%s-000000000000000a-01" % remote_trace_id_hex,
            "tracestate": "dd=s:1;p:000000000000000a",
        }
    )
    assert remote_ctx._is_remote is True

    tracer.context_provider.activate(remote_ctx)
    with tracer.trace("dbspan", service="orders-db") as dbspan:
        # since inject() below will call the sampler we just call the sampler here
        # so sampling priority will align in the traceparent
        tracer.sample(dbspan._local_root)

        # the local child adopts the remote 128-bit trace id, but its own context is local
        assert dbspan.trace_id == int(remote_trace_id_hex, 16)
        assert dbspan.context._is_remote is False

        # MECHANISM: the local child's context shares the remote context's _meta (which holds
        # the extracted W3C traceparent) by reference — this is what carries the remote trace
        # id through to DBM. A copy() that stopped sharing _meta would fail these directly.
        assert dbspan.context._meta is remote_ctx._meta
        assert W3C_TRACEPARENT_KEY in dbspan.context._meta

        # full-mode DBM comment carries the remote 128-bit trace id via the traceparent.
        # Build the expected traceparent from the LITERAL remote id (not read back from
        # dbspan.context._traceparent, which would make the assertion self-referential).
        dbm_propagator = _database_monitoring._DBM_Propagator(0, "query")
        sqlcomment = dbm_propagator._get_dbm_comment(dbspan)
        expected_traceparent = "00-%s-%016x-%s" % (remote_trace_id_hex, dbspan.span_id, dbspan.context._traceflags)
        assert (
            sqlcomment
            == "/*dddbs='orders-db',dde='staging',ddps='orders-app',ddpv='v7343437-d7ac743',traceparent='%s'*/ "
            % (expected_traceparent,)
        )

        # the injected SQL comment carries the remote 128-bit trace id too
        new_args, _ = dbm_propagator.inject(dbspan, ("SELECT 1;",), {})
        injected_sql = new_args[0]
        assert remote_trace_id_hex in injected_sql
        assert dbspan.get_tag(_database_monitoring.DBM_TRACE_INJECTED_TAG) == "true"


@pytest.mark.subprocess(
    env=dict(
        DD_DBM_PROPAGATION_MODE="service",
        DD_DBM_INJECT_SQL_BASEHASH="False",
        DD_SERVICE="orders-app",
        DD_ENV="staging",
        DD_VERSION="v7343437-d7ac743",
    )
)
def test_dbm_not_propagating_base_hash_when_deactivated():
    from ddtrace.internal import process_tags
    from ddtrace.internal.constants import PROPAGATED_HASH
    from ddtrace.propagation import _database_monitoring
    from ddtrace.trace import tracer

    process_tags.compute_base_hash("abc123")

    with tracer.trace("dbspan", service="orders-db") as dbspan:
        dbm_propagator = _database_monitoring._DBM_Propagator(0, "query")

        original_sql = "SELECT * FROM users"
        args = (original_sql,)
        kwargs = {}
        modified_args, _ = dbm_propagator.inject(dbspan, args, kwargs)

        injected_sql = modified_args[0]

        assert "ddsh" not in injected_sql
        assert not dbspan._has_attribute(PROPAGATED_HASH)


@pytest.mark.subprocess(
    env=dict(
        DD_DBM_PROPAGATION_MODE="service",
        DD_DBM_INJECT_SQL_BASEHASH="True",
        DD_SERVICE="orders-app",
        DD_ENV="staging",
        DD_VERSION="v7343437-d7ac743",
    )
)
def test_dbm_propagating_base_hash_when_activated():
    import re

    from ddtrace.internal import process_tags
    from ddtrace.internal.constants import PROPAGATED_HASH
    from ddtrace.propagation import _database_monitoring
    from ddtrace.trace import tracer

    process_tags.compute_base_hash("abc123")

    with tracer.trace("dbspan", service="orders-db") as dbspan:
        dbm_propagator = _database_monitoring._DBM_Propagator(0, "query")

        original_sql = "SELECT * FROM users"
        args = (original_sql,)
        kwargs = {}
        modified_args, _ = dbm_propagator.inject(dbspan, args, kwargs)

        injected_sql = modified_args[0]
        ddsh_value = None

        assert dbspan._has_attribute(PROPAGATED_HASH)
        assert "ddsh" in injected_sql

        match = re.search(r"ddsh='(\d+)'", injected_sql)
        if match:
            ddsh_value = match.group(1)

        assert dbspan._get_str_attribute(PROPAGATED_HASH) == str(process_tags.base_hash)
        assert ddsh_value == dbspan._get_str_attribute(PROPAGATED_HASH)


@pytest.mark.subprocess(
    env=dict(
        DD_DBM_PROPAGATION_MODE="full",
        DD_DBM_INJECT_SQL_BASEHASH="True",
        DD_SERVICE="orders-app",
        DD_ENV="staging",
        DD_VERSION="v7343437-d7ac743",
    )
)
def test_dbm_not_propagating_base_hash_in_full_mode():
    from ddtrace.internal import process_tags
    from ddtrace.internal.constants import PROPAGATED_HASH
    from ddtrace.propagation import _database_monitoring
    from ddtrace.trace import tracer

    process_tags.compute_base_hash("abc123")

    with tracer.trace("dbspan", service="orders-db") as dbspan:
        dbm_propagator = _database_monitoring._DBM_Propagator(0, "query")

        original_sql = "SELECT * FROM users"
        modified_args, _ = dbm_propagator.inject(dbspan, (original_sql,), {})
        injected_sql = modified_args[0]

        assert "traceparent" in injected_sql
        assert "ddsh" not in injected_sql
        assert not dbspan._has_attribute(PROPAGATED_HASH)


@pytest.mark.subprocess(
    env=dict(
        DD_DBM_PROPAGATION_MODE="dynamic_service",
        DD_DBM_INJECT_SQL_BASEHASH="False",
        DD_SERVICE="orders-app",
        DD_ENV="staging",
        DD_VERSION="v7343437-d7ac743",
    )
)
def test_dbm_propagation_dynamic_service_mode():
    import re

    from ddtrace.internal import process_tags
    from ddtrace.internal.constants import PROPAGATED_HASH
    from ddtrace.propagation import _database_monitoring
    from ddtrace.trace import tracer

    process_tags.compute_base_hash("abc123")

    with tracer.trace("dbspan", service="orders-db") as dbspan:
        dbm_propagator = _database_monitoring._DBM_Propagator(0, "query")

        original_sql = "SELECT * FROM users"
        modified_args, modified_kwargs = dbm_propagator.inject(dbspan, (original_sql,), {})
        injected_sql = modified_args[0]

        assert modified_kwargs == {}
        assert "dddbs='orders-db'" in injected_sql
        assert "dde='staging'" in injected_sql
        assert "ddps='orders-app'" in injected_sql
        assert "ddpv='v7343437-d7ac743'" in injected_sql
        assert "traceparent" not in injected_sql
        assert dbspan.get_tag(_database_monitoring.DBM_TRACE_INJECTED_TAG) is None

        match = re.search(r"ddsh='(\d+)'", injected_sql)
        assert match is not None
        assert dbspan._has_attribute(PROPAGATED_HASH)
        assert dbspan._get_str_attribute(PROPAGATED_HASH) == str(process_tags.base_hash)
        assert match.group(1) == dbspan._get_str_attribute(PROPAGATED_HASH)


@pytest.mark.subprocess(
    env=dict(
        DD_DBM_PROPAGATION_MODE="service",
        DD_DBM_INJECT_SQL_BASEHASH="True",
        DD_SERVICE="orders-app",
        DD_ENV="staging",
        DD_VERSION="v7343437-d7ac743",
        DD_EXPERIMENTAL_PROPAGATE_PROCESS_TAGS_ENABLED="false",
    )
)
def test_dbm_not_propagating_when_process_tags_disabled():
    from ddtrace.internal import process_tags
    from ddtrace.internal.constants import PROPAGATED_HASH
    from ddtrace.propagation import _database_monitoring
    from ddtrace.trace import tracer

    process_tags.compute_base_hash("abc123")
    assert process_tags.base_hash is None

    with tracer.trace("dbspan", service="orders-db") as dbspan:
        dbm_propagator = _database_monitoring._DBM_Propagator(0, "query")

        original_sql = "SELECT * FROM users"
        args = (original_sql,)
        kwargs = {}
        modified_args, _ = dbm_propagator.inject(dbspan, args, kwargs)

        injected_sql = modified_args[0]

        assert "ddsh" not in injected_sql
        assert not dbspan._has_attribute(PROPAGATED_HASH)


@pytest.mark.subprocess(
    env=dict(
        DD_DBM_PROPAGATION_MODE="full",
        DD_SERVICE="orders-app",
        DD_ENV="staging",
        DD_VERSION="v7343437-d7ac743",
        DD_TRACE_PEER_SERVICE_DEFAULTS_ENABLED="True",
    )
)
def test_dbm_dddbs_peer_service_enabled():
    from ddtrace.propagation import _database_monitoring
    from ddtrace.trace import tracer

    with tracer.trace("dbname") as dbspan_no_service:
        # when dbm propagation mode is full sql comments should be generated with dbm tags and traceparent keys
        dbm_popagator = _database_monitoring._DBM_Propagator(0, "procedure")
        sqlcomment = dbm_popagator._get_dbm_comment(dbspan_no_service)
        # assert tags sqlcomment contains the correct value
        assert (
            sqlcomment
            == "/*dddbs='orders-app',dde='staging',ddps='orders-app',ddpv='v7343437-d7ac743',traceparent='%s'*/ "
            % (dbspan_no_service.context._traceparent,)
        ), sqlcomment

        with tracer.trace("dbname") as dbspan_with_peer_service:
            dbspan_with_peer_service._set_attribute("db.name", "db-name-test")

            # when dbm propagation mode is full sql comments should be generated with dbm tags and traceparent keys
            dbm_popagator = _database_monitoring._DBM_Propagator(0, "procedure")
            sqlcomment = dbm_popagator._get_dbm_comment(dbspan_with_peer_service)
            # assert tags sqlcomment contains the correct value
            assert (
                sqlcomment == "/*dddb='db-name-test',dddbs='db-name-test',dde='staging',ddps='orders-app',"
                "ddpv='v7343437-d7ac743',traceparent='%s'*/ " % (dbspan_with_peer_service.context._traceparent,)
            ), sqlcomment


@pytest.mark.subprocess(
    env=dict(
        DD_DBM_PROPAGATION_MODE="full",
        DD_SERVICE="orders-app",
        DD_ENV="staging",
        DD_VERSION="v7343437-d7ac743",
    )
)
def test_dbm_peer_entity_tags():
    from ddtrace.propagation import _database_monitoring
    from ddtrace.trace import tracer

    with tracer.trace("dbname") as dbspan:
        dbspan.set_tag("out.host", "some-hostname")
        dbspan.set_tag("db.name", "some-db")

        # since inject() below will call the sampler we just call the sampler here
        # so sampling priority will align in the traceparent
        tracer.sample(dbspan._local_root)

        # when dbm propagation mode is full sql comments should be generated with dbm tags and traceparent keys
        dbm_propagator = _database_monitoring._DBM_Propagator(0, "procedure")
        sqlcomment = dbm_propagator._get_dbm_comment(dbspan)
        # assert tags sqlcomment contains the correct value
        assert (
            sqlcomment == "/*dddb='some-db',dddbs='orders-app',dde='staging',ddh='some-hostname',"
            "ddps='orders-app',ddpv='v7343437-d7ac743',traceparent='%s'*/ " % (dbspan.context._traceparent,)
        ), sqlcomment

        # when dbm propagation mode is service dbm_popagator.inject SHOULD add dbm tags to args/kwargs
        args, kwargs = ("SELECT * from table;",), {}
        new_args, new_kwargs = dbm_propagator.inject(dbspan, args, kwargs.copy())
        assert new_kwargs == {}
        assert new_args == (sqlcomment + args[0],)

        # ensure that dbm tag is set (required in full mode)
        assert dbspan.get_tag(_database_monitoring.DBM_TRACE_INJECTED_TAG) is not None


@pytest.mark.subprocess(
    env=dict(
        DD_DBM_PROPAGATION_MODE="full",
        DD_SERVICE="orders-app",
        DD_ENV="staging",
        DD_VERSION="v7343437-d7ac743",
    )
)
def test_dbm_comment_does_not_reread_peer_service_config_per_span():
    """Regression test for issue #18800.

    ``_get_dbm_comment`` must use the cached peer-service singleton instead of constructing a
    fresh ``PeerServiceConfig()`` per DB span. A fresh instance forced a ``_get_config`` read
    (and a telemetry configuration report) on every query, growing unbounded over the process
    lifetime. Generating many comments must not re-read the config more than once.
    """
    from unittest import mock

    from ddtrace.internal.settings import peer_service
    from ddtrace.propagation import _database_monitoring
    from ddtrace.trace import tracer

    # The DBM path must reference the shared module-level singleton.
    assert _database_monitoring._ps_config is peer_service._ps_config

    # Reset the cache so we can observe how many times the underlying config is read.
    peer_service._ps_config._set_defaults_enabled = None

    real_get_config = peer_service._get_config
    calls = []

    def spy_get_config(name, *args, **kwargs):
        if name == "DD_TRACE_PEER_SERVICE_DEFAULTS_ENABLED":
            calls.append(name)
        return real_get_config(name, *args, **kwargs)

    dbm_propagator = _database_monitoring._DBM_Propagator(0, "query")
    with mock.patch.object(peer_service, "_get_config", spy_get_config):
        for _ in range(25):
            with tracer.trace("dbname") as dbspan:
                dbm_propagator._get_dbm_comment(dbspan)

    # The singleton caches after the first resolution, so the per-span path reads it at most once
    # regardless of how many spans are generated.
    assert len(calls) <= 1, calls


def test_default_sql_injector(caplog):
    # test sql injection with unicode str
    dbm_comment = "/*dddbs='orders-db'*/ "
    str_query = "select * from table;"
    assert default_sql_injector(dbm_comment, str_query) == "/*dddbs='orders-db'*/ select * from table;"

    # test sql injection with uft-8 byte str query
    dbm_comment = "/*dddbs='orders-db'*/ "
    str_query = b"select * from table;"
    assert default_sql_injector(dbm_comment, str_query) == b"/*dddbs='orders-db'*/ select * from table;"

    # test sql injection with a non supported type
    with caplog.at_level(logging.INFO):
        dbm_comment = "/*dddbs='orders-db'*/ "
        non_string_object = object()
        result = default_sql_injector(dbm_comment, non_string_object)
        assert result == non_string_object

    assert "Linking Database Monitoring profiles to spans is not supported for the following query type:" in caplog.text


@pytest.mark.subprocess(
    env=dict(
        DD_DBM_PROPAGATION_MODE="service",
        DD_SERVICE="orders-app",
        DD_ENV="staging",
        DD_VERSION="1.0",
        DD_TRACE_PEER_SERVICE_DEFAULTS_ENABLED="True",
    )
)
def test_dbm_comment_peer_service_uses_get_tag_not_get_tags():
    from unittest import mock

    from ddtrace.propagation import _database_monitoring
    from ddtrace.trace import tracer

    with tracer.trace("dbname", service="orders-db") as dbspan:
        dbspan.set_tag("db.name", "orders")
        dbspan.set_tag("custom.db", "replica-db")

        with mock.patch.object(type(dbspan), "get_tags", side_effect=AssertionError("get_tags should not be called")):
            default_propagator = _database_monitoring._DBM_Propagator(0, "query")
            assert (
                default_propagator._get_dbm_comment(dbspan)
                == "/*dddb='orders',dddbs='orders',dde='staging',ddps='orders-app',ddpv='1.0'*/ "
            )

            custom_tag_propagator = _database_monitoring._DBM_Propagator(0, "query", peer_db_name_tag="custom.db")
            assert (
                custom_tag_propagator._get_dbm_comment(dbspan)
                == "/*dddb='replica-db',dddbs='orders',dde='staging',ddps='orders-app',ddpv='1.0'*/ "
            )


@pytest.mark.subprocess(
    env=dict(
        DD_DBM_PROPAGATION_MODE="service",
        DD_SERVICE="orders-app",
        DD_ENV="staging",
        DD_VERSION="1.0",
    )
)
def test_dbm_comment_cache_hit_and_dynamic_updates():
    from ddtrace import config as dd_config
    from ddtrace.internal.settings._database_monitoring import dbm_config
    from ddtrace.propagation import _database_monitoring
    from ddtrace.trace import tracer

    _database_monitoring._build_static_dbm_metadata.cache_clear()
    propagator = _database_monitoring._DBM_Propagator(0, "query")

    with tracer.trace("dbname", service="orders-db") as dbspan:
        dbspan.set_tag("db.name", "orders")
        dbspan.set_tag("out.host", "db.internal")
        dbspan.set_tag("peer.service", "pg-primary")

        first = propagator._get_dbm_comment(dbspan)
        second = propagator._get_dbm_comment(dbspan)
        assert first == second
        assert first is second
        assert _database_monitoring._build_static_dbm_metadata.cache_info().hits == 1

        # Dynamic changes to config and span tags are immediately reflected
        dd_config.service = "billing-app"
        dd_config.env = "prod"
        dd_config.version = "2.0"
        dbspan.set_tag("db.name", "billing")
        updated = propagator._get_dbm_comment(dbspan)
        assert updated == (
            "/*dddb='billing',dddbs='orders-db',dde='prod',ddh='db.internal',"
            "ddprs='pg-primary',ddps='billing-app',ddpv='2.0'*/ "
        )

        # Switching propagation mode dynamically from service -> full -> disabled
        dbm_config.propagation_mode = "full"
        full_comment = propagator._get_dbm_comment(dbspan)
        assert full_comment == (
            "/*dddb='billing',dddbs='orders-db',dde='prod',ddh='db.internal',"
            "ddprs='pg-primary',ddps='billing-app',ddpv='2.0',traceparent='%s'*/ " % dbspan.context._traceparent
        )

        dbm_config.propagation_mode = "disabled"
        assert propagator._get_dbm_comment(dbspan) is None


@pytest.mark.subprocess(
    env=dict(
        DD_DBM_PROPAGATION_MODE="full",
        DD_SERVICE="orders app,v1%2",
        DD_ENV="prod'env",
        DD_VERSION="v1/2?x=3",
    )
)
def test_dbm_comment_equivalence_edge_cases():
    from unittest import mock

    from ddtrace import config as dd_config
    from ddtrace.internal.settings._database_monitoring import dbm_config
    from ddtrace.propagation import _database_monitoring
    from ddtrace.trace import tracer
    from ddtrace.vendor.sqlcommenter import _generate_comment_from_metadata
    from ddtrace.vendor.sqlcommenter import generate_sql_comment

    def reference_comment(generator, tags):
        comment = generator(**tags)
        return comment.strip() + " " if comment else ""

    # Special characters, SQL comment generator and pymongo metadata generator
    for generator in (generate_sql_comment, _generate_comment_from_metadata):
        propagator = _database_monitoring._DBM_Propagator(0, "query", comment_generator=generator)
        with tracer.trace("dbname", service="db/main svc") as dbspan:
            dbspan.set_tag("db.name", "my db,100%")
            dbspan.set_tag("out.host", "host:5432")
            dbspan.set_tag("peer.service", "pg'primary")

            expected_tags = {
                "ddps": dd_config.service,
                "dde": dd_config.env,
                "ddpv": dd_config.version,
                "dddbs": dbspan.service,
                "dddb": "my db,100%",
                "ddh": "host:5432",
                "ddprs": "pg'primary",
                "traceparent": dbspan.context._traceparent,
            }
            assert propagator._get_dbm_comment(dbspan) == reference_comment(generator, expected_tags)

            # Non-standard traceparent values requiring quoting or newline escaping
            for weird_tp in ("", "00-abc%20def-01", "00-abc'def-01", "00-abc\n", None):
                span_proxy = mock.Mock(wraps=dbspan)
                span_proxy.service = dbspan.service
                span_proxy.context = mock.Mock(_traceparent=weird_tp)
                expected_tags["traceparent"] = weird_tp
                assert propagator._get_dbm_comment(span_proxy) == reference_comment(generator, expected_tags)

    # All-None metadata vs empty-string metadata
    dd_config.service = None
    dd_config.env = None
    dd_config.version = None
    propagator = _database_monitoring._DBM_Propagator(0, "query")
    with tracer.trace("dbname", service=None) as dbspan:
        dbspan.service = None
        dbm_config.propagation_mode = "service"
        assert propagator._get_dbm_comment(dbspan) == ""

        dbm_config.propagation_mode = "full"
        assert propagator._get_dbm_comment(dbspan) == "/*traceparent='%s'*/ " % dbspan.context._traceparent

        dd_config.env = ""
        dbm_config.propagation_mode = "service"
        assert propagator._get_dbm_comment(dbspan) == "/*dde=''*/ "

    # Custom comment_generator still receives full kwargs dict
    captured = {}

    def custom_generator(**kwargs):
        captured.clear()
        captured.update(kwargs)
        return "  custom_comment  "

    custom_propagator = _database_monitoring._DBM_Propagator(0, "query", comment_generator=custom_generator)
    with tracer.trace("dbname", service="custom-db") as dbspan:
        dbspan.set_tag("db.name", "custom-db-name")
        assert custom_propagator._get_dbm_comment(dbspan) == "custom_comment "
        assert captured == {
            "ddps": None,
            "dde": "",
            "ddpv": None,
            "dddbs": "custom-db",
            "dddb": "custom-db-name",
        }
